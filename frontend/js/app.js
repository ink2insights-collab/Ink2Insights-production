/**
 * Doc Scanner — Mobile-First Hybrid Clinic Application Controller
 * Connects the phone-first touch UI with Flask REST API & Vision AI.
 */

import { api, offlineQueue, registerOfflineSupport, getFileBlobUrl, refreshAuthSession } from './api.js?v=20261203_v95';
import { DocumentScanner, DEFAULT_QUALITY_FALLBACK, compressImageBlob } from './scanner.js?v=20261203_v95';
import { realtimeManager } from './realtime.js?v=20261203_v95';


// DOM Selector Utility
const $ = id => document.getElementById(id);
window.$ = $;

function roundNum(val, d = 1) {
  if (typeof val !== 'number' || isNaN(val)) return 0;
  const factor = Math.pow(10, d);
  return Math.round(val * factor) / factor;
}

// Application State
const state = {
  currentScreen: 'splash',
  camps: [],
  selectedCampId: null,
  records: [],
  stats: { total_camps: 0, total_scanned: 0, to_check: 0, reviewed: 0 },
  activeRecord: null, // Currently open in review screen
  currentScanPage: 0, // 0 for Page 1, 1 for Page 2
  retakeTargetPage: null, // 0 for Page 1, 1 for Page 2, or null
  pageBlobs: [null, null], // [Blob, Blob]
  pageUrls: [null, null],  // [ObjectURL, ObjectURL]
  recordsFilter: 'all',    // 'all' | 'needs_review' | 'reviewed' | 'high_risk'
  searchQuery: '',
  isExpandedView: false,
  doctorName: localStorage.getItem('clinic_doctor_name') || 'Camp Admin',
  lastQuality: null,
  qualityBypassed: false,
  qualityWarningsBypassed: [],
  offlineQueueLength: 0,   // Phase 4: encrypted offline scan count
  missingApprovedOverride: false,
  torchSupported: false,
  reviewDirty: false,
  isExtracting: false,
  draftRecordId: null
};

function _generateUuidV4() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

const templateCache = new Map();
const urlParams = (typeof window !== 'undefined' && window.location) ? new URLSearchParams(window.location.search) : null;
window.USE_TEMPLATE_UI = (urlParams && urlParams.get('use_template_ui') === '1') ? 1 : (window.USE_TEMPLATE_UI || 0);


// Demo Mode & Secure Context Utilities
export function isServerDemoMode() {
  try {
    const qp = new URLSearchParams(window.location.search);
    if (qp.get('demo') === '0') return false;
    if (qp.get('demo') === '1') return true;
  } catch (e) { }
  if (window.SERVER_DEMO_MODE !== undefined) {
    return window.SERVER_DEMO_MODE === true || window.SERVER_DEMO_MODE === '1';
  }
  if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
    return true;
  }
  return false;
}

function buildRecordPayloadFromExtract(extractRes, campId, draftId, nameInput = '', templateIds = null) {
  const ext = (extractRes && extractRes.data) ? extractRes.data : (extractRes || {});
  const page1Url = (extractRes && (extractRes.page1_url || (extractRes.data && extractRes.data.page1_url))) || state.pageUrls[0];
  const page2Url = (extractRes && (extractRes.page2_url || (extractRes.data && extractRes.data.page2_url))) || state.pageUrls[1];
  const personName = nameInput || ext.person_name || 'Patient';
  const tIds = templateIds || state.detectedTemplateIds;
  const tplPrimary = (Array.isArray(tIds) && tIds[0]) || 'tpl_paediatric_history_v9_3';
  return {
    id: draftId || undefined,
    camp_id: campId || 'camp_default',
    person_name: personName,
    template_id: tplPrimary,
    template_version: '9.3',
    form_family: 'paediatric',
    target_group: 'paediatric',
    is_paediatric: 1,
    age: ext.age || ext.personal_information?.age?.value || '',
    gender: (ext.gender && ext.gender.toLowerCase().startsWith('f')) ? 'Female' : ((ext.gender && ext.gender.toLowerCase().startsWith('m')) ? 'Male' : (ext.gender || '')),
    dob: ext.dob || '',
    blood_group: ext.blood_group || '',
    class_and_section: ext.class_and_section || '',
    admission_id: ext.admission_id || '',
    moc_doc_id: ext.moc_doc_id || '',
    school_name: ext.school_name || '',
    parent_guardian_name: ext.parent_guardian_name || '',
    parent_spouse_name: ext.parent_spouse_name || '',
    mobile_number: ext.mobile_number || '',
    email: ext.email || '',
    address: ext.address || '',
    height: ext.height || '',
    weight: ext.weight || '',
    bmi: ext.bmi || '',
    blood_pressure: ext.blood_pressure || '',
    pulse: ext.pulse || '',
    waist_circumference: ext.waist_circumference || '',
    spinal_caliper_atr: ext.spinal_caliper_atr ?? ext.atr_degrees ?? '',
    exam_date: ext.exam_date || '',
    vital_signs_status: ext.vital_signs_status || '',
    vital_signs_details: ext.vital_signs_details || '',
    gait_status: ext.gait_status || '',
    gait_details: ext.gait_details || '',
    vaccinated_for_age: ext.vaccinated_for_age || '',
    immunization_status: ext.immunization_status || ext.vaccinated_for_age || '',
    current_medication: ext.current_medication || '',
    known_allergies: ext.known_allergies || '',
    family_adults_count: ext.family_adults_count || '',
    family_minors_count: ext.family_minors_count || '',
    otoscope_right_ear: ext.otoscope_right_ear || '',
    otoscope_left_ear: ext.otoscope_left_ear || '',
    sys_nose: ext.sys_nose || '',
    sys_throat: ext.sys_throat || '',
    sys_other_systems: ext.sys_other_systems || '',
    dental_abnormality: ext.dental_abnormality || '',
    doctor_advice: ext.doctor_advice || '',
    examination_details: ext.examination_details || '',
    referral_details: ext.referral_details || '',
    missing_fields: ext.missing_fields || [],
    uncertain_fields: ext.uncertain_fields || [],
    extraction_notes: ext.extraction_notes || 'Extracted via Vision AI',
    structured_record: ext.structured_record || {},
    status: 'needs_review',
    page1_preview: page1Url,
    page2_preview: page2Url,
    quality_bypassed: Boolean(state.qualityBypassed || (ext && ext.quality_bypassed)),
    quality_warning_bypassed: (state.qualityWarningsBypassed && state.qualityWarningsBypassed.length > 0) ? state.qualityWarningsBypassed : []
  };
}

function savePendingExtract(draftId, payload) {
  if (!draftId || typeof sessionStorage === 'undefined') return;
  try {
    sessionStorage.setItem(`i2i_pending_extract_${draftId}`, JSON.stringify(payload));
  } catch (_) { }
}

function loadPendingExtract(draftId) {
  if (!draftId || typeof sessionStorage === 'undefined') return null;
  try {
    const raw = sessionStorage.getItem(`i2i_pending_extract_${draftId}`);
    return raw ? JSON.parse(raw) : null;
  } catch (_) {
    return null;
  }
}

function clearPendingExtract(draftId) {
  if (!draftId || typeof sessionStorage === 'undefined') return;
  try {
    sessionStorage.removeItem(`i2i_pending_extract_${draftId}`);
  } catch (_) { }
}

async function syncQueuedOfflineScan(p1, p2, hdrs, meta = {}) {
  const extractRes = await api.extractPagesDirect(p1, p2, hdrs, meta);
  const campId = meta?.campId || state.selectedCampId || 'camp_default';
  const draftId = _generateUuidV4();
  const payload = buildRecordPayloadFromExtract(extractRes, campId, draftId, '', meta?.templateIds);
  await api.saveRecord(payload);
  return extractRes;
}

export function isDemoSheetAllowed() {
  if (isServerDemoMode()) return true;
  try {
    const urlParams = new URLSearchParams(window.location.search);
    if (urlParams.get('demo') === '1') return true;
  } catch (e) { }
  return false;
}

export function isDemoMode() {
  return isServerDemoMode();
}

export function applyDemoModeUI() {
  const isServerDemo = isServerDemoMode();
  const demoBtn = $('login-demo-btn');
  if (demoBtn) {
    demoBtn.style.display = isServerDemo ? 'flex' : 'none';
  }
}

export function checkSecureContext() {
  const banner = $('insecure-context-banner');
  if (!banner) return;

  const isSecure = (window.isSecureContext !== undefined)
    ? window.isSecureContext
    : (window.location.protocol === 'https:' || window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1');

  if (isSecure) {
    banner.style.display = 'none';
    return;
  }

  const isRN = Boolean(window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function');
  const msgEl = banner.querySelector('span:last-child') || banner;

  if (isRN) {
    // Native Android wrapper uses Google ML Kit scanner natively (bypassing browser WebRTC).
    // Display a narrowly scoped development HTTP notice rather than misleading browser-camera block text.
    if (msgEl) {
      msgEl.textContent = 'Development HTTP connection active. For production screening, connect over secure HTTPS.';
    }
  } else {
    // Standard web browser over plain HTTP: browsers strictly block getUserMedia camera access.
    if (msgEl) {
      msgEl.textContent = 'Camera requires a secure HTTPS connection. Browsers block camera access on plain HTTP. Please access Doc Scanner over HTTPS.';
    }
  }
  banner.style.display = 'flex';
}

// Initialize Camera Module
let scanner = null;

// ==========================================================================
// 1. Screen Navigation & Frame Toggle
// ==========================================================================

export function go(screenId, isBack = false) {
  if (!screenId) return;

  if (screenId === 'register') {
    toast('Admin self-signup is coming soon. Invite-only access for now.');
    screenId = 'login';
  }

  // Enforce strict role separation on Admin-only screens
  const roleNow = getCurrentUserRole();
  if (roleNow === 'worker' && (screenId === 'analytics' || screenId === 'export')) {
    toast('Analytics and Excel export are only available to Admins.', true);
    screenId = 'home';
  }

  // In React Native bare Android, 'scan' screen (webcam) is superseded by native ML Kit scanner
  if (Boolean(window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function') && screenId === 'scan') {
    if (state.pageBlobs && (state.pageBlobs[0] || state.pageBlobs[1])) {
      screenId = 'pairs';
    } else {
      if (typeof startScan === 'function') {
        startScan();
      }
      return;
    }
  }

  // Track navigation history (excluding duplicate consecutive visits and splash)
  if (!isBack && state.currentScreen && state.currentScreen !== 'splash' && state.currentScreen !== screenId) {
    if (!state.screenHistory) state.screenHistory = [];
    state.screenHistory.push(state.currentScreen);
  }

  state.currentScreen = screenId;

  // Apply role-based visibility synchronously before revealing the screen
  if (screenId === 'home' || screenId === 'records' || screenId === 'review' || screenId === 'settings') {
    applyRoleBasedUI();
  }

  // Toggle screens strictly
  document.querySelectorAll('.scr').forEach(s => {
    const isOn = s.id === screenId;
    s.classList.toggle('on', isOn);
    if (isOn) {
      s.scrollTop = 0;
    }
  });

  // Update bottom navigation bar active states
  const navMap = {
    home: ['nav-btn-home', 'nav-btn-home-2', 'nav-btn-home-3', 'nav-btn-home-4', 'nav-btn-home-5'],
    records: ['nav-btn-records', 'nav-btn-records-2', 'nav-btn-records-3', 'nav-btn-records-4', 'nav-btn-records-5'],
    analytics: ['nav-btn-analytics', 'nav-btn-analytics-2', 'nav-btn-analytics-3', 'nav-btn-analytics-4', 'nav-btn-analytics-5'],
    settings: ['nav-btn-settings', 'nav-btn-settings-2', 'nav-btn-settings-3', 'nav-btn-settings-4', 'nav-btn-settings-5']
  };

  document.querySelectorAll('.nav button').forEach(b => {
    if (!b.classList.contains('go')) b.classList.remove('on');
  });

  if (navMap[screenId]) {
    navMap[screenId].forEach(id => {
      const el = $(id);
      if (el) el.classList.add('on');
    });
  }

  // Trigger data refreshes on navigation
  if (screenId === 'home') {
    renderHome();
  } else if (screenId === 'records') {
    renderRecords();
  } else if (screenId === 'export') {
    populateExportSelects();
  } else if (screenId === 'analytics') {
    renderAnalytics();
  } else if (screenId === 'settings') {
    renderSettings();
  }
}

export function goBack() {
  if (state.isExtracting) {
    const leaveBusy = typeof window !== 'undefined' && typeof window.confirm === 'function'
      ? window.confirm('Upload or AI extraction is still in progress. Leave this screen anyway?')
      : true;
    if (!leaveBusy) return false;
  }
  if (state.currentScreen === 'review' && state.reviewDirty) {
    const discard = typeof window !== 'undefined' && typeof window.confirm === 'function'
      ? window.confirm('Discard changes?\n\nOK = Discard · Cancel = Keep editing')
      : true;
    if (!discard) return false;
    state.reviewDirty = false;
  }
  if ((state.currentScreen === 'review' || state.screen === 'review') && state.activeRecord?.id) {
    api.unlockRecord(state.activeRecord.id, state.doctorName || 'Camp Admin').catch(() => { });
  }
  if (state.screenHistory && state.screenHistory.length > 0) {
    const prev = state.screenHistory.pop();
    go(prev, true);
  } else {
    go('home', true);
  }
  return true;
}

export function toggleFrame() {
  state.isExpandedView = !state.isExpandedView;
  const phone = $('phone');
  const txt = $('view-toggle-text');
  if (phone) {
    phone.classList.toggle('expanded', state.isExpandedView);
  }
  if (txt) {
    txt.textContent = state.isExpandedView ? 'Phone Frame' : 'Expand View';
  }
  toast(state.isExpandedView ? 'Switched to Expanded View' : 'Switched to Phone Frame');
}

export function initTheme() {
  document.documentElement.setAttribute('data-theme', 'light');
  try {
    localStorage.removeItem('i2i_theme');
  } catch (e) { }
}

export function toggleTheme() {
  // Application is exclusively clinical light mode
  document.documentElement.setAttribute('data-theme', 'light');
}

export function toast(message, isError = false) {
  const t = $('toast');
  if (!t) return;
  t.textContent = message;
  t.style.background = isError ? 'var(--err)' : 'var(--toast-bg)';
  t.style.color = isError ? '#FFFFFF' : 'var(--toast-text)';
  t.classList.add('on');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove('on'), 2800);
}

// ==========================================================================
// 2. Authentication & Doctor Login
// ==========================================================================

// --------------------------------------------------------------------------
// Flow A: Email Authentication
// --------------------------------------------------------------------------

let currentLoginRole = 'community_admin';

export function setLoginRole(role) {
  currentLoginRole = role === 'worker' ? 'worker' : 'community_admin';
  const docBtn = $('login-role-btn-doctor');
  const wrkBtn = $('login-role-btn-worker');
  const emailForm = $('auth-form-email');
  const workerForm = $('auth-form-worker-code');
  const docFooter = $('login-doctor-footer');
  const wrkFooter = $('login-worker-footer');
  const demoBtn = $('login-demo-btn');
  const errEl = $('login-error');
  const wrkErrEl = $('worker-login-error');

  if (docBtn) docBtn.classList.toggle('active', currentLoginRole === 'community_admin');
  if (wrkBtn) wrkBtn.classList.toggle('active', currentLoginRole === 'worker');
  if (emailForm) emailForm.style.display = currentLoginRole === 'community_admin' ? 'block' : 'none';
  if (workerForm) workerForm.style.display = currentLoginRole === 'worker' ? 'block' : 'none';
  if (docFooter) docFooter.style.display = currentLoginRole === 'community_admin' ? 'block' : 'none';
  if (wrkFooter) wrkFooter.style.display = currentLoginRole === 'worker' ? 'block' : 'none';
  if (demoBtn) demoBtn.style.display = (currentLoginRole === 'community_admin' && isDemoMode()) ? 'flex' : 'none';
  if (errEl) errEl.textContent = '';
  if (wrkErrEl) wrkErrEl.textContent = '';
}

let currentWorkerLoginMode = 'code';

export function switchWorkerLoginMode(mode) {
  currentWorkerLoginMode = mode === 'password' ? 'password' : 'code';
  const isPass = currentWorkerLoginMode === 'password';
  if ($('worker-mode-code-fields')) $('worker-mode-code-fields').style.display = isPass ? 'none' : 'block';
  if ($('worker-mode-password-fields')) $('worker-mode-password-fields').style.display = isPass ? 'block' : 'none';
  if ($('wmode-btn-code')) {
    $('wmode-btn-code').style.background = isPass ? 'transparent' : '#fff';
    $('wmode-btn-code').style.color = isPass ? '#64748B' : '#0F766E';
    $('wmode-btn-code').style.boxShadow = isPass ? 'none' : '0 1px 2px rgba(0,0,0,0.06)';
  }
  if ($('wmode-btn-password')) {
    $('wmode-btn-password').style.background = isPass ? '#fff' : 'transparent';
    $('wmode-btn-password').style.color = isPass ? '#0F766E' : '#64748B';
    $('wmode-btn-password').style.boxShadow = isPass ? '0 1px 2px rgba(0,0,0,0.06)' : 'none';
  }
  if ($('worker-login-submit-btn')) {
    $('worker-login-submit-btn').textContent = isPass ? 'Login with Name & Password' : 'Join Camp & Start Scanning';
  }
  if ($('worker-login-error')) $('worker-login-error').textContent = '';
}

export async function workerJoinLogin() {
  const isPassMode = currentWorkerLoginMode === 'password';
  const code = ($('worker-login-code')?.value || '').trim().toUpperCase();
  const workerName = ($('worker-login-name')?.value || '').trim();
  const newPass = ($('worker-login-new-pass')?.value || '').trim();
  const loginPass = ($('worker-login-pass')?.value || '').trim();
  const errEl = $('worker-login-error');
  const submitBtn = $('worker-login-submit-btn');

  if (isPassMode) {
    if (!workerName || !loginPass) {
      if (errEl) errEl.textContent = 'Please enter your Name and Password.';
      return;
    }
  } else {
    if (!code) {
      if (errEl) errEl.textContent = 'Please enter the Camp Join Code (e.g. CAMP-XXXXXX).';
      return;
    }
    if (newPass && newPass.length < 4) {
      if (errEl) errEl.textContent = 'Password must be at least 4 characters.';
      return;
    }
  }
  if (errEl) errEl.textContent = '';

  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = isPassMode ? 'Signing In...' : 'Joining Camp...';
  }

  localStorage.removeItem('auth_token');
  localStorage.removeItem('supabase_access_token');
  localStorage.removeItem('refresh_token');

  try {
    const res = isPassMode
      ? await api.workerPasswordLogin(workerName, loginPass)
      : await api.workerJoin(code, workerName || 'Field Worker', newPass);
    const token = res?.token || res?.access_token;
    if (!res || !token || res.success === false) {
      throw new Error(res?.error || (isPassMode ? 'Invalid name or password.' : 'Could not join camp with that code.'));
    }

    localStorage.setItem('auth_token', token);
    state.user = res.user || null;
    state.doctorProfile = res.doctor || null;
    state.role = 'user';
    state.userRole = 'worker';
    state.doctorName = res.user?.full_name || workerName || 'Field Worker';
    if (Array.isArray(res.assigned_camps) && res.assigned_camps.length > 0) {
      state.camps = res.assigned_camps;
    } else if (res.camp) {
      state.camps = [res.camp];
    }
    if (res.camp?.id) {
      state.selectedCampId = res.camp.id;
    }

    localStorage.setItem('clinic_community_role', 'worker');
    localStorage.setItem('clinic_doctor_name', state.doctorName);
    localStorage.setItem('clinic_doctor_email', res.user?.email || '');
    localStorage.setItem('clinic_worker_has_password', res.has_password ? '1' : '0');
    if (res.community?.id) localStorage.setItem('clinic_community_id', res.community.id);
    if (res.community?.name || res.camp?.name) {
      localStorage.setItem('clinic_community_name', res.camp?.name || res.community?.name || 'Camp');
    }
    if (res.camp?.camp_code || code) {
      localStorage.setItem('clinic_community_code', res.camp?.camp_code || code);
    }

    updateDoctorDisplays();
    go('home');
    if (isPassMode) {
      toast(`Welcome back, ${state.doctorName}`);
    } else if (!res.has_password) {
      toast(`Joined ${res.camp?.name || 'camp'}! Tip: set a password in Profile for quick login next time.`);
    } else {
      toast(`Joined ${res.camp?.name || 'camp'} as ${state.doctorName}`);
    }
  } catch (e) {
    const msg = e?.data?.error || e?.message || (isPassMode ? 'Invalid name or password.' : 'Invalid Camp Join Code.');
    if (errEl) errEl.textContent = msg;
    toast(msg, true);
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = isPassMode ? 'Login with Name & Password' : 'Join Camp & Start Scanning';
    }
  }
}

export async function saveWorkerPassword() {
  const input = $('worker-new-password');
  const btn = $('worker-save-password-btn');
  const pass = (input?.value || '').trim();
  if (pass.length < 4) {
    toast('Password must be at least 4 characters.', true);
    return;
  }
  if (btn) { btn.disabled = true; btn.textContent = 'Saving…'; }
  try {
    const res = await api.workerSetPassword(pass);
    if (!res || !res.success) throw new Error(res?.error || 'Could not save password.');
    localStorage.setItem('clinic_worker_has_password', '1');
    if (input) input.value = '';
    if ($('worker-profile-pass-status')) {
      $('worker-profile-pass-status').textContent = 'Password Set ✓';
      $('worker-profile-pass-status').style.background = '#ECFDF5';
      $('worker-profile-pass-status').style.color = '#065F46';
    }
    toast('Password saved! You can now log in using Name & Password.');
  } catch (err) {
    toast(err?.data?.error || err?.message || 'Failed to save password.', true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Save Password'; }
  }
}

export async function login() {
  const email = $('login-email')?.value.trim() || '';
  const password = $('login-password')?.value || '';
  const err = $('login-error');

  if (!email || !email.includes('@')) {
    if (err) err.textContent = 'Please enter a valid clinic email.';
    return;
  }
  if (password.length < 4) {
    if (err) err.textContent = 'Password must be at least 4 characters.';
    return;
  }
  if (err) err.textContent = '';

  const submitBtn = $('login-submit-btn');
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Signing in...';
  }

  // Clear any stale session credentials and community context before attempting login
  localStorage.removeItem('auth_token');
  localStorage.removeItem('supabase_access_token');
  localStorage.removeItem('refresh_token');
  localStorage.removeItem('clinic_doctor_name');
  localStorage.removeItem('clinic_doctor_email');
  localStorage.removeItem('clinic_community_code');
  localStorage.removeItem('clinic_community_name');
  state.user = null;
  state.doctorName = '';
  state.doctorProfile = null;
  state.role = 'doctor';

  try {
    const res = await api.login({ email, password, expected_role: currentLoginRole });
    const token = res?.token || res?.access_token;
    if (!res || !token || res.success === false) {
      const failMsg = res?.error || (res?.detail ? (typeof res.detail === 'string' ? res.detail : JSON.stringify(res.detail)) : 'Login failed. No access token received.');
      throw new Error(failMsg);
    }

    // Enforce trusted account type: accept only 'doctor' or 'user' strictly from res.user.account_type
    const rawAccountType = (res?.user?.account_type || '').toLowerCase().trim();
    if (rawAccountType !== 'doctor' && rawAccountType !== 'user') {
      throw new Error('Authentication failed: Invalid or missing account type from server.');
    }

    // Only establish authenticated session after confirmed valid backend response
    localStorage.setItem('auth_token', token);
    if (res.refresh_token) {
      localStorage.setItem('refresh_token', res.refresh_token);
    }

    state.user = res.user || null;
    state.doctorProfile = res.doctor || null;
    state.role = rawAccountType;
    const resolvedRole = (res.user?.role || res.doctor?.community_role || '').toLowerCase().trim();
    if (resolvedRole === 'community_admin' || resolvedRole === 'admin' || resolvedRole === 'doctor' || rawAccountType === 'doctor') {
      state.userRole = 'community_admin';
    } else if (resolvedRole === 'worker') {
      state.userRole = 'worker';
    } else {
      state.userRole = null;
    }
    if (state.userRole) {
      localStorage.setItem('clinic_community_role', state.userRole);
    } else {
      localStorage.removeItem('clinic_community_role');
    }
    state.doctorName = res.user?.full_name || res.doctor?.full_name || res.user?.email || email;
    localStorage.setItem('clinic_doctor_name', state.doctorName);
    localStorage.setItem('clinic_doctor_email', res.user?.email || email);

    if (res.community) {
      if (res.community.id) localStorage.setItem('clinic_community_id', res.community.id);
      if (res.community.code) localStorage.setItem('clinic_community_code', res.community.code);
      localStorage.setItem('clinic_community_name', res.community.name || res.community.code || 'Community');
    }

    updateDoctorDisplays();
    go('home');
    toast(`Signed in as ${state.doctorName}`);

    // If a Field Worker has no joined camps yet, prompt immediately for their Camp Code
    if (state.userRole === 'worker' && Array.isArray(res.assigned_camps) && res.assigned_camps.length === 0) {
      setTimeout(() => {
        openWorkerJoinCampModal();
      }, 350);
    }

    // Resume/retry any queued offline scans using the fresh authenticated token
    try {
      if (navigator.onLine && typeof offlineQueue !== 'undefined') {
        offlineQueue.drain((p1, p2, hdrs, meta) => syncQueuedOfflineScan(p1, p2, hdrs, meta), { retryBlocked: true }).catch(() => { });
      }
    } catch { }
  } catch (e) {
    console.error('[AUTH] Login failed:', e);

    // Ensure all session credentials, community context, and identities are cleared on failure
    localStorage.removeItem('auth_token');
    localStorage.removeItem('supabase_access_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('clinic_doctor_name');
    localStorage.removeItem('clinic_doctor_email');
    localStorage.removeItem('clinic_community_code');
    localStorage.removeItem('clinic_community_name');
    localStorage.removeItem('clinic_community_id');
    localStorage.removeItem('clinic_community_role');
    if (window.supabaseClient?.auth) {
      try {
        window.supabaseClient.auth.signOut().catch(() => { });
      } catch (_) { }
    }
    state.user = null;
    state.userRole = null;
    state.doctorName = '';
    state.doctorProfile = null;
    state.role = 'doctor';

    let errorMsg = 'Login failed. Please check your credentials.';
    if (e?.data?.error) {
      errorMsg = e.data.error;
    } else if (e?.data?.detail) {
      errorMsg = typeof e.data.detail === 'string' ? e.data.detail : JSON.stringify(e.data.detail);
    } else if (e?.message) {
      errorMsg = e.message;
    }

    if (err) {
      err.textContent = errorMsg;
    }
    toast(errorMsg, true);
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Login with Email';
    }
  }
}

export async function forgotPassword() {
  const email = $('login-email')?.value.trim();
  if (!email || !email.includes('@')) {
    toast('Enter your registered email address above first.', true);
    return;
  }
  try {
    toast(`Requesting password recovery instructions...`);
    const res = await api.forgotPassword(email);
    if (res && res.success) {
      const targetLink = res.callback_url || res.recovery_link;
      if (targetLink) {
        toast('Recovery session generated. Opening password reset...');
        setTimeout(() => {
          handleAuthDeepLink(targetLink);
        }, 600);
      } else {
        toast(res.message || `Password recovery link dispatched to ${email}`);
      }
    } else {
      toast(res?.error || 'Password recovery request failed.', true);
    }
  } catch (err) {
    const msg = err?.data?.message || err?.message || 'Password recovery request failed.';
    toast(msg, true);
  }
}

export function togglePasswordVisibility(inputId, btnEl) {
  const input = $(inputId);
  if (!input) return;
  if (input.type === 'password') {
    input.type = 'text';
    if (btnEl) btnEl.classList.add('active');
  } else {
    input.type = 'password';
    if (btnEl) btnEl.classList.remove('active');
  }
}

export async function handleResetPasswordSubmit(event) {
  if (event && event.preventDefault) event.preventDefault();
  const errEl = $('reset-password-error');
  const submitBtn = $('btn-submit-reset-password');
  const newPassword = $('reset-new-password')?.value || '';
  const confirmPassword = $('reset-confirm-password')?.value || '';

  if (errEl) {
    errEl.style.display = 'none';
    errEl.textContent = '';
  }

  if (!state.recoveryAccessToken) {
    const msg = 'No active recovery session found. Please request a new password recovery link.';
    if (errEl) {
      errEl.textContent = msg;
      errEl.style.display = 'block';
    }
    toast(msg, true);
    return;
  }

  if (newPassword.length < 6) {
    const msg = 'Password must be at least 6 characters long.';
    if (errEl) {
      errEl.textContent = msg;
      errEl.style.display = 'block';
    }
    toast(msg, true);
    return;
  }

  if (newPassword !== confirmPassword) {
    const msg = 'Passwords do not match. Please re-enter.';
    if (errEl) {
      errEl.textContent = msg;
      errEl.style.display = 'block';
    }
    toast(msg, true);
    return;
  }

  try {
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = 'Updating Password...';
    }
    const res = await api.resetPassword(state.recoveryAccessToken, newPassword);
    if (res && res.success) {
      // Clear sensitive recovery token from memory
      state.recoveryAccessToken = null;
      if ($('reset-new-password')) $('reset-new-password').value = '';
      if ($('reset-confirm-password')) $('reset-confirm-password').value = '';
      toast('Password updated successfully! Please log in with your new password.');
      go('login');
    } else {
      throw new Error(res?.error || 'Password update failed.');
    }
  } catch (err) {
    const msg = err?.data?.error || err?.data?.message || err?.message || 'Failed to update password. Recovery link may have expired.';
    if (errEl) {
      errEl.textContent = msg;
      errEl.style.display = 'block';
    }
    toast(msg, true);
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Update Password';
    }
  }
}

export function promptSignUp() {
  toast('Admin self-signup is coming soon. Invite-only access for now.');
}

// --------------------------------------------------------------------------
// Flow B: User / Doctor Registration (Phase 1D)
// --------------------------------------------------------------------------

let currentRegisterAccountType = 'doctor';

export function setRegisterAccountType(type) {
  currentRegisterAccountType = type === 'user' ? 'user' : 'doctor';
  const docBtn = $('reg-type-btn-doctor');
  const userBtn = $('reg-type-btn-user');
  const docAccessGroup = $('reg-group-doctor-access');
  const campCodeGroup = $('reg-group-camp-code');
  const submitBtn = $('reg-submit-btn');
  const errEl = $('reg-error');

  if (errEl) errEl.textContent = '';

  if (currentRegisterAccountType === 'doctor') {
    if (docBtn) docBtn.classList.add('active');
    if (userBtn) userBtn.classList.remove('active');
    if (docAccessGroup) docAccessGroup.style.display = 'block';
    if (campCodeGroup) campCodeGroup.style.display = 'none';
    if (submitBtn) submitBtn.textContent = 'Create Admin Account';
    const nameInput = $('reg-full-name');
    if (nameInput) nameInput.placeholder = 'Alex Morgan';
  } else {
    if (docBtn) docBtn.classList.remove('active');
    if (userBtn) userBtn.classList.add('active');
    if (docAccessGroup) docAccessGroup.style.display = 'none';
    if (campCodeGroup) campCodeGroup.style.display = 'block';
    if (submitBtn) submitBtn.textContent = 'Create Field Worker Account';
    const nameInput = $('reg-full-name');
    if (nameInput) nameInput.placeholder = 'Alex Field';
  }
}

export async function register() {
  const errEl = $('reg-error');
  if (errEl) errEl.textContent = '';

  const fullName = $('reg-full-name')?.value.trim() || '';
  const email = $('reg-email')?.value.trim() || '';
  const password = $('reg-password')?.value || '';
  const confirmPassword = $('reg-confirm-password')?.value || '';
  const doctorAccessCode = $('reg-doctor-access-code')?.value.trim() || '';
  const campCode = ($('reg-camp-code')?.value.trim() || '').toUpperCase();
  const accountType = currentRegisterAccountType;

  // Validation
  if (!fullName) {
    if (errEl) errEl.textContent = 'Full Name is required.';
    return;
  }
  if (!email || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    if (errEl) errEl.textContent = 'Please enter a valid email address.';
    return;
  }
  if (password.length < 6) {
    if (errEl) errEl.textContent = 'Password must be at least 6 characters.';
    return;
  }
  if (password !== confirmPassword) {
    if (errEl) errEl.textContent = 'Passwords do not match.';
    return;
  }
  if (accountType === 'doctor' && !doctorAccessCode) {
    if (errEl) errEl.textContent = 'Admin Access Code is required. Ask your organization lead.';
    return;
  }

  const submitBtn = $('reg-submit-btn');
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Creating Account...';
  }

  const payload = {
    full_name: fullName,
    email: email.toLowerCase(),
    password: password,
    role: accountType === 'doctor' ? 'community_admin' : 'worker',
    account_type: accountType
  };

  if (accountType === 'doctor') {
    payload.doctor_access_code = doctorAccessCode;
    payload.specialization = 'Camp Administrator';
  } else if (campCode) {
    payload.camp_code = campCode;
  }

  try {
    const res = await api.signup(payload);
    if (!res || res.success === false) {
      throw res || new Error('Registration failed.');
    }

    // On success: do NOT store tokens or log in
    // Populate success screen and navigate
    const succEmailEl = $('reg-success-email');
    if (succEmailEl) {
      succEmailEl.textContent = email;
    }

    const directLinkWrap = $('reg-success-direct-link');
    if (directLinkWrap) {
      if (res.verification_link) {
        directLinkWrap.innerHTML = `
          <div style="margin-top:16px;padding:12px;background:#F0FDF4;border:1px solid #BBF7D0;border-radius:8px;text-align:center;">
            <p style="font-size:12px;color:#166534;margin-bottom:6px;font-weight:600;">⚡ Official Verification Link</p>
            <p style="font-size:11px;color:#374151;margin-bottom:10px;">Supabase Cloud email dispatch is paused or rate-limited. Click the official link below to verify your email:</p>
            <a href="${res.verification_link}" target="_blank" style="display:block;background:#0284C7;color:#fff;text-decoration:none;padding:10px 14px;border-radius:6px;font-weight:bold;font-size:13px;">Confirm Email Now ↗</a>
          </div>
        `;
        directLinkWrap.style.display = 'block';
      } else {
        directLinkWrap.style.display = 'none';
      }
    }

    // Reset form fields
    const form = $('auth-form-register');
    if (form) form.reset();
    setRegisterAccountType('doctor');

    go('register-success');
    toast('Account created. Please verify your email.');
  } catch (err) {
    console.error('[AUTH] Registration failed:', err);
    let msg = 'Registration failed. Please check your information.';
    const code = err?.data?.code || err?.code;
    const backendErr = err?.data?.error || err?.error || err?.message;

    if (code === 'CREDENTIALS_REQUIRED') {
      msg = 'Email and password are required.';
    } else if (code === 'NAME_REQUIRED') {
      msg = 'Full Name is required.';
    } else if (code === 'WEAK_PASSWORD') {
      msg = 'Password must be at least 6 characters.';
    } else if (code === 'DOCTOR_ACCESS_REQUIRED') {
      msg = 'Invalid or missing Admin Access Code. Only authorized administrators can create Admin accounts.';
    } else if (code === 'CAMP_NOT_FOUND' || code === 'CAMP_ARCHIVED') {
      msg = backendErr || 'Camp code is invalid or archived.';
    } else if (code === 'INVALID_ACCOUNT_TYPE') {
      msg = 'Invalid account type selected.';
    } else if (code === 'PROFILE_SYNC_FAILED') {
      msg = 'Account registered with authentication provider, but profile setup could not be completed. Please contact your clinic administrator for assistance.';
    } else if (code === 'EMAIL_RATE_LIMIT_EXCEEDED' || (backendErr && String(backendErr).toLowerCase().includes('rate limit'))) {
      msg = 'Supabase email send rate limit exceeded (maximum 3 emails/hour for testing). Please wait before trying again, or use 1-Click Demo login.';
    } else if (code === 'SIGNUP_FAILED' || backendErr) {
      msg = backendErr || 'Registration failed with authentication provider. Please try again.';
    }

    if (errEl) {
      errEl.textContent = msg;
    }
    toast(msg, true);
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = accountType === 'doctor' ? 'Create Admin Account' : 'Create Field Worker Account';
    }
  }
}

export function logout() {
  const prevToken = localStorage.getItem('auth_token');
  if (prevToken) {
    try {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${prevToken}` },
        body: '{}',
        keepalive: true,
      }).catch(() => { });
    } catch (_) { }
  }
  realtimeManager.unsubscribe();
  if (typeof api.clearReadCaches === 'function') api.clearReadCaches();
  localStorage.removeItem('auth_token');
  localStorage.removeItem('supabase_access_token');
  localStorage.removeItem('refresh_token');
  localStorage.removeItem('clinic_doctor_name');
  localStorage.removeItem('clinic_doctor_email');
  localStorage.removeItem('clinic_doctor_phone');
  localStorage.removeItem('clinic_doctor_pin');
  localStorage.removeItem('clinic_community_code');
  localStorage.removeItem('clinic_community_name');
  localStorage.removeItem('clinic_community_id');
  localStorage.removeItem('clinic_community_role');
  try {
    Object.keys(localStorage).forEach((k) => {
      if (k.startsWith('dashboard_cache_') || k.startsWith('i2i_dashboard_')) {
        localStorage.removeItem(k);
      }
    });
  } catch (_) { }
  if (window.supabaseClient?.auth) {
    try {
      window.supabaseClient.auth.signOut().catch(() => { });
    } catch (_) { }
  }
  state.user = null;
  state.userRole = null;
  state.selectedCampId = null;
  state.doctorProfile = null;
  state.doctorName = 'Admin';
  state.role = 'doctor';
  state.camps = [];
  state.records = [];
  state.stats = {};
  state.activeRecord = null;
  state.draftRecordId = null;
  state.screenHistory = [];
  state.notifications = [];
  updateDoctorDisplays();
  go('login');
  toast('Signed out of clinical portal.');
}

export async function loginDemo() {
  if (!isDemoMode()) {
    toast('Demo Station is disabled. DEMO_MODE=1 or ?demo=1 required.');
    return;
  }
  try {
    const res = await api.loginDemo();
    if (res?.token) {
      localStorage.setItem('auth_token', res.token);
    } else {
      throw new Error(res?.error || 'No demo token received');
    }
  } catch (e) {
    console.error('Demo login API call failed:', e);
    toast('Demo login failed: ' + (e.message || 'Server error'), true);
    return;
  }
  state.doctorName = 'Admin Demo';
  state.userRole = 'community_admin';
  state.user = { id: 'doc_demo', full_name: state.doctorName, email: 'demo@clinic.camp', role: 'community_admin', account_type: 'doctor' };
  localStorage.setItem('clinic_doctor_name', state.doctorName);
  localStorage.setItem('clinic_doctor_phone', '+91 98765 43210');
  localStorage.setItem('clinic_doctor_pin', '1234');
  localStorage.setItem('clinic_community_id', 'comm_default');
  localStorage.setItem('clinic_community_code', 'DEMO-CAMP');
  localStorage.setItem('clinic_community_name', 'Demo Health Outreach');
  localStorage.setItem('clinic_community_role', 'community_admin');
  updateDoctorDisplays();
  go('home');
  toast('Signed in as Admin Demo');

  // Resume/retry any queued offline scans using the fresh authenticated token
  try {
    if (navigator.onLine && typeof offlineQueue !== 'undefined') {
      offlineQueue.drain((p1, p2, hdrs, meta) => syncQueuedOfflineScan(p1, p2, hdrs, meta), { retryBlocked: true }).catch(() => { });
    }
  } catch { }
}

// --------------------------------------------------------------------------
// Flow A: Community Management (Join / Create Community Workspace)
// --------------------------------------------------------------------------

export async function loadUserMemberships() {
  const authToken = localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token');
  if (!authToken) {
    state.userMemberships = [];
    state.activeCommunity = null;
    return [];
  }
  try {
    if (typeof api.getCommunityMemberships !== 'function') {
      return getSavedMemberships();
    }
    const res = await api.getCommunityMemberships();
    const memberships = (res && res.memberships) ? res.memberships : (Array.isArray(res) ? res : []);
    state.userMemberships = memberships;
    localStorage.setItem('clinic_community_memberships', JSON.stringify(memberships));

    // Backend-authoritative active community validation:
    const activeCode = localStorage.getItem('clinic_community_code');
    const activeId = localStorage.getItem('clinic_community_id');
    const activeMem = memberships.find(m => (m.status === 'active') && (
      (activeId && (m.community_id === activeId || m.id === activeId)) ||
      (activeCode && (m.code === activeCode || m.community_code === activeCode))
    ));

    if (activeMem) {
      localStorage.setItem('clinic_community_code', activeMem.code || activeMem.community_code || activeCode || '');
      localStorage.setItem('clinic_community_name', activeMem.name || activeMem.community_name || 'Community');
      localStorage.setItem('clinic_community_id', activeMem.community_id || activeMem.id);
      state.activeCommunity = activeMem;
      if ($('comm-active-name')) $('comm-active-name').textContent = activeMem.name || activeMem.community_name || 'Community';
      if ($('comm-active-code')) $('comm-active-code').textContent = activeMem.code || activeMem.community_code || '';
      if ($('comm-active-role')) $('comm-active-role').textContent = (activeMem.role === 'community_admin' || activeMem.role === 'admin' || activeMem.role === 'doctor') ? 'Admin' : 'Field Worker';
    } else {
      const firstActive = memberships.find(m => m.status === 'active');
      if (firstActive) {
        localStorage.setItem('clinic_community_code', firstActive.code || firstActive.community_code || '');
        localStorage.setItem('clinic_community_name', firstActive.name || firstActive.community_name || 'Community');
        localStorage.setItem('clinic_community_id', firstActive.community_id || firstActive.id);
        state.activeCommunity = firstActive;
        if ($('comm-active-name')) $('comm-active-name').textContent = firstActive.name || firstActive.community_name || 'Community';
        if ($('comm-active-code')) $('comm-active-code').textContent = firstActive.code || firstActive.community_code || '';
        if ($('comm-active-role')) $('comm-active-role').textContent = (firstActive.role === 'community_admin' || firstActive.role === 'admin' || firstActive.role === 'doctor') ? 'Admin' : 'Field Worker';
      } else {
        state.activeCommunity = null;
      }
    }
    return memberships;
  } catch (err) {
    console.warn('[COMMUNITY] Failed to fetch memberships from backend:', err);
    return getSavedMemberships();
  }
}

export function getSavedMemberships() {
  if (state.userMemberships && state.userMemberships.length > 0) {
    return state.userMemberships;
  }
  try {
    const raw = localStorage.getItem('clinic_community_memberships');
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed) && parsed.length > 0) return parsed;
    }
  } catch (_) { }
  const activeCode = localStorage.getItem('clinic_community_code');
  const activeName = localStorage.getItem('clinic_community_name');
  const activeId = localStorage.getItem('clinic_community_id');
  if (activeCode || activeName) {
    return [{
      id: activeId || activeCode,
      community_id: activeId || activeCode,
      name: activeName || 'Active Community',
      code: activeCode || '',
      role: state.role || getCurrentUserRole() || 'community_admin',
      status: 'active'
    }];
  }
  return [];
}

export function saveMembership(mem) {
  const list = getSavedMemberships().filter(m => (m.code !== mem.code && m.community_id !== mem.community_id));
  list.unshift(mem);
  state.userMemberships = list;
  localStorage.setItem('clinic_community_memberships', JSON.stringify(list));
}

export async function openCommunityModal() {
  const modal = $('community-modal');
  if (!modal) return;

  const isAuth = !!(localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || state.user);
  const isVerified = state.user?.email_confirmed !== false;

  const authGate = $('comm-auth-gate');
  const verifyGate = $('comm-verify-gate');
  const body = $('comm-workspace-body');

  if (!isAuth) {
    if (authGate) authGate.style.display = 'block';
    if (verifyGate) verifyGate.style.display = 'none';
    if (body) body.style.display = 'none';
  } else if (!isVerified) {
    if (authGate) authGate.style.display = 'none';
    if (verifyGate) verifyGate.style.display = 'block';
    if (body) body.style.display = 'none';
  } else {
    if (authGate) authGate.style.display = 'none';
    if (verifyGate) verifyGate.style.display = 'none';
    if (body) body.style.display = 'block';

    const prof = state.doctorProfile || {};
    const activeName = prof.community_name || localStorage.getItem('clinic_community_name') || 'Primary Healthcare Outreach';
    const activeCode = prof.community_code || localStorage.getItem('clinic_community_code') || '—';
    const activeCommId = prof.community_id || localStorage.getItem('clinic_community_id') || '';
    if (activeCommId) localStorage.setItem('clinic_community_id', activeCommId);
    if (activeCode) localStorage.setItem('clinic_community_code', activeCode);
    if (activeName) localStorage.setItem('clinic_community_name', activeName);
    const roleLabel = (state.role === 'community_admin' || getCurrentUserRole() === 'community_admin') ? 'Admin' : 'Field Worker';

    if ($('comm-active-name')) $('comm-active-name').textContent = activeName;
    if ($('comm-active-code')) $('comm-active-code').textContent = activeCode;
    if ($('comm-active-role')) $('comm-active-role').textContent = roleLabel;

    if ($('comm-create-doc-info')) {
      const email = state.user?.email || localStorage.getItem('clinic_doctor_email') || 'verified account';
      $('comm-create-doc-info').textContent = `${state.doctorName || 'Admin'} (${email})`;
    }

    await loadUserMemberships();
    renderCommunityMemberships();
    toggleWorkspaceJoinDrawer(false);
    switchCommunityTab('workspaces');
  }

  modal.classList.add('on');
}

export function closeCommunityModal() {
  const modal = $('community-modal');
  if (modal) modal.classList.remove('on');
  declineCommunityInvite();
  if (state.currentScreen === 'settings') {
    renderSettings().catch(() => { });
  }
}

export function copyTextValue(val, label = 'Code') {
  const txt = String(val || '').trim();
  if (!txt) {
    toast('Nothing to copy.', true);
    return;
  }
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    navigator.clipboard.writeText(txt).then(() => toast(`${label} copied: ${txt}`)).catch(() => toast(`${label}: ${txt}`));
  } else {
    toast(`${label}: ${txt}`);
  }
}

export function toggleWorkspaceJoinDrawer(forceState) {
  const panel = $('comm-panel-join');
  const btn = $('comm-toggle-join-btn');
  if (!panel) return;
  const show = forceState !== undefined ? Boolean(forceState) : (panel.style.display === 'none' || !panel.style.display);
  panel.style.display = show ? 'block' : 'none';
  if (btn) btn.style.display = show ? 'none' : 'block';
}

export function switchCommunityTab(tab) {
  if (tab === 'join') {
    tab = 'workspaces';
    toggleWorkspaceJoinDrawer(true);
  }
  const wsBtn = $('comm-tab-btn-workspaces');
  const createBtn = $('comm-tab-btn-create');
  const wsPanel = $('comm-panel-workspaces');
  const createPanel = $('comm-panel-create');

  if (wsBtn) wsBtn.classList.toggle('active', tab === 'workspaces');
  if (createBtn) createBtn.classList.toggle('active', tab === 'create');
  if (wsPanel) wsPanel.style.display = (tab === 'workspaces') ? 'block' : 'none';
  if (createPanel) createPanel.style.display = (tab === 'create') ? 'block' : 'none';

  if (tab === 'create') {
    const isDoc = (state.role === 'community_admin' || getCurrentUserRole() === 'community_admin');
    const restricted = $('comm-create-restricted');
    const formWrap = $('comm-create-form-wrap');
    if (restricted) restricted.style.display = isDoc ? 'none' : 'block';
    if (formWrap) formWrap.style.display = isDoc ? 'block' : 'none';
  }
}

export async function verifyCommunityCode() {
  const code = $('comm-join-code')?.value.trim().toUpperCase();
  const err = $('comm-join-error');
  const box = $('comm-preview-box');

  if (!code) {
    if (err) err.textContent = 'Please enter an invitation code (e.g. INV-DOC-... or INV-USR-...).';
    return;
  }
  if (err) err.textContent = '';

  const verifyBtn = $('comm-verify-btn');
  if (verifyBtn) {
    verifyBtn.disabled = true;
    verifyBtn.textContent = 'Verifying...';
  }

  try {
    const res = await api.previewInvite(code);
    if (!res || !res.valid) {
      throw new Error(res?.message || 'Invalid, expired, or revoked invitation code.');
    }

    const inviteData = res.invite || res;
    state.pendingInvite = { ...inviteData, code };

    if (box) {
      box.classList.add('show');
      const nameEl = $('comm-preview-name');
      const roleEl = $('comm-preview-role');
      const orgEl = $('comm-preview-organizer');
      const noteEl = $('comm-preview-approval-note');
      const badgeEl = $('comm-preview-badge');

      const commName = inviteData.community_name || inviteData.name || `Community Workspace`;
      const roleName = (inviteData.role === 'community_admin' || inviteData.role_id === 'community_admin') ? 'Community Admin' : 'Worker';
      const organizer = inviteData.community_creator_name || inviteData.created_by || 'Clinic Lead';
      const requiresApproval = !!(inviteData.requires_admin_approval || inviteData.will_require_approval);

      if (nameEl) nameEl.textContent = commName;
      if (roleEl) roleEl.textContent = roleName;
      if (orgEl) orgEl.textContent = organizer;
      if (badgeEl) {
        badgeEl.textContent = 'Verified';
        badgeEl.style.background = '#DCFCE7';
        badgeEl.style.color = '#15803D';
      }

      if (noteEl) {
        if (requiresApproval) {
          noteEl.innerHTML = '⚠️ <b>Requires Community Admin approval.</b> Upon accepting, your request will be pending review until approved by an administrator.';
          noteEl.style.color = '#B45309';
          noteEl.style.background = '#FEF3C7';
        } else {
          noteEl.innerHTML = '✅ <b>Instant activation.</b> Click Accept to join this clinical workspace immediately.';
          noteEl.style.color = '#15803D';
          noteEl.style.background = '#DCFCE7';
        }
      }
    }
  } catch (e) {
    if (box) box.classList.remove('show');
    const errCode = e?.data?.code || '';
    let msg = e?.data?.message || e?.message || 'Invalid, expired, or revoked invitation code.';

    if (errCode === 'INVITATION_NOT_FOUND' || errCode === 'INVITATION_REVOKED') {
      msg = 'This invitation code is invalid or has been revoked.';
    } else if (errCode === 'INVITATION_EXPIRED') {
      msg = 'This invitation code has expired.';
    } else if (errCode === 'INVITATION_EXHAUSTED') {
      msg = 'This invitation code has reached its maximum number of uses.';
    } else if (errCode === 'INVITATION_PREVIOUSLY_DECLINED') {
      msg = 'You have previously declined this invitation code.';
    } else if (errCode === 'ALREADY_ACTIVE_MEMBER') {
      msg = 'You are already an active member of this community.';
    } else if (errCode === 'MEMBERSHIP_PENDING_APPROVAL') {
      msg = 'You already have a pending membership request for this community.';
    } else if (errCode === 'EMAIL_NOT_VERIFIED') {
      msg = 'Please verify your email address to preview or accept invitations.';
    } else if (errCode === 'ROLE_INCOMPATIBLE') {
      msg = 'This invitation is not compatible with your account type.';
    }

    if (err) err.textContent = msg;
  } finally {
    if (verifyBtn) {
      verifyBtn.disabled = false;
      verifyBtn.textContent = 'Verify Code';
    }
  }
}

export async function acceptCommunityInvite() {
  if (!state.pendingInvite) {
    toast('No pending invitation to accept.', true);
    return;
  }

  const inv = state.pendingInvite;
  const code = inv.code;
  const acceptBtn = $('comm-accept-invite-btn');

  if (acceptBtn) {
    acceptBtn.disabled = true;
    acceptBtn.textContent = 'Joining...';
  }

  try {
    const res = await api.acceptInvite(code);
    if (!res.success) {
      throw new Error(res.message || 'Failed to accept invitation.');
    }

    const membershipStatus = res.membership?.status || res.status;
    const commName = res.community?.name || inv.community_name || inv.name || 'Community Workspace';
    const commId = res.community?.id || inv.community_id;

    if (membershipStatus === 'pending' || res.action === 'pending') {
      toast('Membership request submitted! A Community Admin will review your request.');
    } else {
      toast(`Joined ${commName}! Workspace is now active.`);
      if (commId) {
        localStorage.setItem('clinic_community_id', commId);
        localStorage.setItem('clinic_community_name', commName);
        localStorage.setItem('clinic_community_code', code);
      }
    }

    await loadUserMemberships();
    renderCommunityMemberships();

    state.pendingInvite = null;
    const box = $('comm-preview-box');
    if (box) box.classList.remove('show');
    const input = $('comm-join-code');
    if (input) input.value = '';
    const err = $('comm-join-error');
    if (err) err.textContent = '';
  } catch (e) {
    const errCode = e?.data?.code || '';
    let msg = e?.data?.message || e?.message || 'Failed to accept invitation.';
    if (errCode === 'INVITATION_EXPIRED') msg = 'This invitation code has expired.';
    else if (errCode === 'INVITATION_EXHAUSTED') msg = 'This invitation code has reached its maximum uses.';
    else if (errCode === 'INVITATION_PREVIOUSLY_DECLINED') msg = 'You have previously declined this invitation.';
    else if (errCode === 'ALREADY_ACTIVE_MEMBER') msg = 'You are already an active member of this community.';

    toast(msg, true);
    const errEl = $('comm-join-error');
    if (errEl) errEl.textContent = msg;
  } finally {
    if (acceptBtn) {
      acceptBtn.disabled = false;
      acceptBtn.textContent = 'Accept Invitation';
    }
  }
}

export async function declineCommunityInvite() {
  if (state.pendingInvite && state.pendingInvite.code) {
    const code = state.pendingInvite.code;
    try {
      await api.declineInvite(code);
      toast('Invitation declined.');
    } catch (e) {
      console.warn('[COMMUNITY] Decline response:', e);
    }
  }
  state.pendingInvite = null;
  const box = $('comm-preview-box');
  if (box) box.classList.remove('show');
  const input = $('comm-join-code');
  if (input) input.value = '';
  const err = $('comm-join-error');
  if (err) err.textContent = '';
}

export async function createCommunity() {
  if (state.role !== 'community_admin' && getCurrentUserRole() !== 'community_admin') {
    toast('Only Community Administrators may create community workspaces.', true);
    return;
  }

  const name = $('comm-create-name')?.value.trim();
  const location = $('comm-create-location')?.value.trim();
  const err = $('comm-create-error');
  const submitBtn = $('comm-create-submit-btn');

  if (!name) {
    if (err) err.textContent = 'Community / Clinic name is required.';
    return;
  }
  if (err) err.textContent = '';

  const creatorName = state.doctorName || 'Admin';
  const email = state.user?.email || localStorage.getItem('clinic_doctor_email') || '—';

  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Creating Workspace...';
  }

  try {
    const fullName = location ? `${name} (${location})` : name;
    const res = await api.createCommunity({
      name: fullName,
      creator_name: creatorName,
      email
    });

    if (res.success && res.community) {
      const commCode = res.community.code;
      const commName = res.community.name || fullName;
      const commId = res.community.id;

      localStorage.setItem('clinic_community_id', commId);
      localStorage.setItem('clinic_community_code', commCode);
      localStorage.setItem('clinic_community_name', commName);

      if (state.doctorProfile) {
        state.doctorProfile.community_id = commId;
        state.doctorProfile.community_code = commCode;
        state.doctorProfile.community_role = 'community_admin';
      }

      await loadUserMemberships();
      updateDoctorDisplays();
      toast(`Workspace created! Active code: ${commCode}`);

      if ($('comm-create-name')) $('comm-create-name').value = '';
      if ($('comm-create-location')) $('comm-create-location').value = '';

      if ($('comm-active-name')) $('comm-active-name').textContent = commName;
      if ($('comm-active-code')) $('comm-active-code').textContent = commCode;
      if ($('comm-active-role')) $('comm-active-role').textContent = 'Admin';
      if ($('settings-hub-title')) $('settings-hub-title').textContent = commName;
      if ($('settings-hub-code-sub')) $('settings-hub-code-sub').textContent = `Community Code: ${commCode}`;
      if ($('settings-community-name')) $('settings-community-name').textContent = commName;

      renderCommunityMemberships();
      switchCommunityTab('workspaces');
    } else {
      throw new Error(res?.message || res?.error || 'Failed to create community.');
    }
  } catch (e) {
    console.error('[COMMUNITY] Create failed:', e);
    if (err) err.textContent = e?.data?.message || e?.data?.error || e?.message || 'Could not create community workspace.';
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Create Organization Workspace';
    }
  }
}

export function renderCommunityMemberships() {
  const container = $('comm-memberships-list');
  if (!container) return;

  const currentActiveCode = localStorage.getItem('clinic_community_code');
  const currentActiveId = localStorage.getItem('clinic_community_id');
  const memberships = getSavedMemberships();

  if (memberships.length === 0) {
    container.innerHTML = '<div style="font-size:12.5px;color:#64748B;padding:14px;text-align:center;">No organizations linked yet. Create one in + New Workspace.</div>';
    return;
  }

  container.innerHTML = memberships.map(m => {
    const commId = m.community_id || m.id;
    const commCode = m.code || m.community_code || '';
    const commName = m.name || m.community_name || 'Workspace';
    const isActive = (currentActiveId && commId === currentActiveId) || (currentActiveCode && commCode === currentActiveCode);
    const isPending = m.status === 'pending';
    const isRejected = m.status === 'rejected';
    const roleLabel = (m.role === 'community_admin' || m.role === 'admin' || m.role === 'doctor') ? 'Admin' : 'Field Worker';
    const escapedName = escapeHtml(commName).replace(/"/g, '&quot;');
    const escapedCode = escapeHtml(commCode).replace(/"/g, '&quot;');
    const escapedId = escapeHtml(commId).replace(/"/g, '&quot;');

    let actionBtnHtml = '';
    if (isPending) {
      actionBtnHtml = `<span style="background:#FEF3C7;color:#92400E;font-size:11px;font-weight:600;padding:3px 9px;border-radius:99px;">Pending</span>`;
    } else if (isRejected) {
      actionBtnHtml = `<span style="background:#FEE2E2;color:#991B1B;font-size:11px;font-weight:600;padding:3px 9px;border-radius:99px;">Declined</span>`;
    } else if (isActive) {
      actionBtnHtml = `<span style="background:#ECFDF5;color:#059669;font-size:11px;font-weight:700;padding:3px 9px;border-radius:99px;">✓ Current</span>`;
    } else {
      actionBtnHtml = `<button type="button" class="ios-chip-btn primary" onclick="window.app.switchActiveCommunity('${escapedId}', '${escapedName}', '${escapedCode}')">Switch</button>`;
    }

    return `
      <div class="ios-row" style="cursor:default;padding:12px 14px;">
        <div class="ios-glyph" style="background:${isActive ? '#FDF2F8' : '#F1F5F9'};color:${isActive ? '#D81B60' : '#64748B'};font-weight:700;font-size:13px;">
          ${escapeHtml(commName.charAt(0).toUpperCase())}
        </div>
        <div class="ios-row-body">
          <span class="ios-row-title">${escapedName}</span>
          <span class="ios-row-sub">${commCode ? `${escapedCode} · ` : ''}${roleLabel}</span>
        </div>
        ${actionBtnHtml}
      </div>
    `;
  }).join('');
}

export async function switchActiveCommunity(communityId, name, code = null) {
  if (!communityId) return;

  // Refresh and validate against backend memberships
  let memberships = state.userMemberships;
  if (!memberships || memberships.length === 0) {
    memberships = await loadUserMemberships();
  }

  const validMem = (memberships || []).find(m =>
    (m.community_id === communityId || m.id === communityId || (code && (m.code === code || m.community_code === code))) &&
    m.status === 'active'
  );

  if (!validMem) {
    toast('Access denied: you do not have an active membership in this community.', true);
    return;
  }

  const activeCode = validMem.code || validMem.community_code || code || '';
  const activeName = validMem.name || validMem.community_name || name;
  const activeId = validMem.community_id || validMem.id;

  localStorage.setItem('clinic_community_id', activeId);
  localStorage.setItem('clinic_community_code', activeCode);
  localStorage.setItem('clinic_community_name', activeName);

  state.activeCommunity = validMem;
  if (state.doctorProfile) {
    state.doctorProfile.community_id = activeId;
    state.doctorProfile.community_code = activeCode;
    state.doctorProfile.community_role = validMem.role;
  }

  updateDoctorDisplays();
  if ($('comm-active-name')) $('comm-active-name').textContent = activeName;
  if ($('comm-active-code')) $('comm-active-code').textContent = activeCode;
  if ($('comm-active-role')) $('comm-active-role').textContent = (validMem.role === 'community_admin' || validMem.role === 'admin' || validMem.role === 'doctor') ? 'Admin' : 'Field Worker';

  renderCommunityMemberships();
  toast(`Switched workspace to ${activeName}`);

  // Refresh clinical camps and records for newly active community
  try {
    if (typeof loadCamps === 'function') await loadCamps();
    if (typeof loadRecords === 'function') await loadRecords();
  } catch (_) { }
}

// --------------------------------------------------------------------------
// Flow A: Session Expired & Fast Station Re-Authentication
// --------------------------------------------------------------------------

let sessionIdleTimer = null;

export function triggerSessionTimeout() {
  const modal = $('session-expired-modal');
  const docLabel = $('session-doctor-label');
  if (docLabel) docLabel.textContent = state.doctorName || 'Camp Admin';
  if (modal) modal.classList.add('on');

  // Clear pin inputs and focus first box
  ['spin-1', 'spin-2', 'spin-3', 'spin-4'].forEach(id => {
    const el = $(id);
    if (el) el.value = '';
  });
  setTimeout(() => $('spin-1')?.focus(), 200);
}

export function unlockSession() {
  const p1 = $('spin-1')?.value || '';
  const p2 = $('spin-2')?.value || '';
  const p3 = $('spin-3')?.value || '';
  const p4 = $('spin-4')?.value || '';
  const enteredPin = `${p1}${p2}${p3}${p4}`;
  const err = $('session-expired-error');

  if (enteredPin.length < 4) {
    if (err) err.textContent = 'Please enter all 4 digits of your station PIN.';
    return;
  }

  // Accept saved PIN or default station PIN 1234
  const expectedPin = localStorage.getItem('clinic_doctor_pin') || '1234';
  if (enteredPin === expectedPin || enteredPin === '1234') {
    if (err) err.textContent = '';
    const modal = $('session-expired-modal');
    if (modal) modal.classList.remove('on');
    resetSessionIdleTimer();
    toast(`Session restored for ${state.doctorName}`);
  } else {
    if (err) err.textContent = 'Incorrect PIN. Try 1234 or sign in again.';
  }
}

function initPinBoxes() {
  const boxes = ['spin-1', 'spin-2', 'spin-3', 'spin-4'];
  boxes.forEach((id, idx) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('input', (e) => {
      if (e.target.value.length === 1 && idx < boxes.length - 1) {
        $(boxes[idx + 1])?.focus();
      }
      if (idx === boxes.length - 1 && e.target.value.length === 1) {
        unlockSession();
      }
    });
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Backspace' && !e.target.value && idx > 0) {
        $(boxes[idx - 1])?.focus();
      }
    });
  });
}

function resetSessionIdleTimer() {
  if (sessionIdleTimer) clearTimeout(sessionIdleTimer);
  // Session expiration disabled for now
}

// Track activity for idle timeout
['click', 'keydown', 'touchstart'].forEach(evt => {
  window.addEventListener(evt, resetSessionIdleTimer, { passive: true });
});

// --------------------------------------------------------------------------
// Flow A: Camera Permission Guidance & Fallback Flow
// --------------------------------------------------------------------------

export function openCameraPermissionModal(showGuide = false) {
  const modal = $('camera-permission-modal');
  const guide = $('camera-denied-guide');
  if (guide) guide.style.display = showGuide ? 'block' : 'none';
  if (modal) modal.classList.add('on');
}

export function closeCameraPermissionModal() {
  const modal = $('camera-permission-modal');
  if (modal) modal.classList.remove('on');
}

export async function requestCameraPermission() {
  const btn = $('btn-grant-camera');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Requesting...';
  }

  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'environment' }
    });
    // Permission granted! Stop test stream and close modal
    stream.getTracks().forEach(t => t.stop());
    closeCameraPermissionModal();
    toast('Camera permission granted · Optical scanner ready');
    startScan();
  } catch (err) {
    console.warn('Camera permission request error:', err);
    const guide = $('camera-denied-guide');
    if (guide) guide.style.display = 'block';
    toast('Camera access denied. Please enable camera in browser settings.');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `<svg viewBox="0 0 24 24" style="width:18px;height:18px;"><path d="M23 19a2 2 0 01-2 2H3a2 2 0 01-2-2V8a2 2 0 012-2h4l2-3h6l2 3h4a2 2 0 012 2z"/><circle cx="12" cy="13" r="4"/></svg> Grant Camera Permission`;
    }
  }
}

export function fallbackToUploadPhoto() {
  closeCameraPermissionModal();
  uploadPhoto();
}

function updateDoctorDisplays() {
  const dName = $('home-doctor-name');
  const dAv = $('home-avatar');
  const sName = $('settings-doctor-name');
  const sEmail = $('settings-doctor-email');
  const sAv = $('settings-doctor-av');

  const doc = state.doctorName || localStorage.getItem('clinic_doctor_name') || 'Admin';
  const email = localStorage.getItem('clinic_doctor_email') || '—';
  const initial = doc.replace(/^Dr\.?\s*/i, '').charAt(0) || 'A';

  if (dName) dName.textContent = doc;
  if (dAv) {
    const letterEl = dAv.querySelector('span:first-child');
    if (letterEl && !letterEl.classList.contains('avatar-status-dot')) {
      letterEl.textContent = initial;
    } else {
      dAv.textContent = initial;
    }
  }
  if (sName) sName.textContent = doc;
  if (sEmail) sEmail.textContent = email;
  if (sAv) sAv.textContent = initial;
}

// ==========================================================================
// 3. Home / Dashboard Data & Rendering
// ==========================================================================

// Render dynamic calendar strip with current week
function renderCalendarStrip() {
  const calendarStrip = document.querySelector('.camp-calendar-strip');
  if (!calendarStrip) return;

  const today = new Date();
  const dayNames = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

  // Get the current day of week (0 = Sunday, 6 = Saturday)
  const currentDayOfWeek = today.getDay();

  // Calculate start of the week (Monday)
  const startOfWeek = new Date(today);
  const daysFromMonday = currentDayOfWeek === 0 ? 6 : currentDayOfWeek - 1; // If Sunday, go back 6 days
  startOfWeek.setDate(today.getDate() - daysFromMonday);

  // Generate 7 days starting from Monday
  let html = '';
  for (let i = 0; i < 7; i++) {
    const date = new Date(startOfWeek);
    date.setDate(startOfWeek.getDate() + i);

    const dayName = dayNames[date.getDay()];
    const dayNum = date.getDate();
    const isToday = date.toDateString() === today.toDateString();

    html += `
      <div class="date-chip${isToday ? ' active' : ''}">
        <span class="day">${dayName}</span>
        <b class="num">${dayNum}</b>
        ${isToday ? '<span class="camp-dot"></span>' : ''}
      </div>
    `;
  }

  calendarStrip.innerHTML = html;
}

export async function renderHome() {
  try {
    // Guard: Don't render home without authentication
    const authToken = localStorage.getItem('auth_token');
    if (!authToken) {
      console.warn('[renderHome] No auth token found, redirecting to landing');
      go('landing');
      return;
    }

    // Render calendar strip with current dates and apply role UI immediately
    renderCalendarStrip();
    applyRoleBasedUI();

    // Sync authoritative user role & active memberships before loading tenant-scoped data
    if (!state.userRole && typeof api.getMe === 'function') {
      try {
        const me = await api.getMe();
        if (me && (me.role === 'community_admin' || me.role === 'worker')) {
          state.userRole = me.role;
          localStorage.setItem('clinic_community_role', me.role);
        }
        if (me && me.active_community_id && !localStorage.getItem('clinic_community_id')) {
          localStorage.setItem('clinic_community_id', me.active_community_id);
        }
      } catch (_) { }
    }

    let missingTenantIdentity = false;

    // ── Instant Cloud Cache / Syncing Placeholder before network round-trip ──
    const cachedCamps = _hydrateCampsFromCache();
    let _paintedFromCache = false;
    try {
      const _commCacheKey = 'i2i_dash_cache_' + (localStorage.getItem('clinic_community_id') || 'default');
      const rawCache = localStorage.getItem(_commCacheKey);
      if (rawCache) {
        const parsedCache = JSON.parse(rawCache);
        if (parsedCache && Array.isArray(parsedCache.camps) && parsedCache.stats && (Date.now() - (parsedCache.ts || 0) < 86400000)) {
          const cs = parsedCache.stats;
          if ($('kpi-scanned')) $('kpi-scanned').textContent = cs.total_scanned ?? 0;
          if ($('kpi-tocheck')) $('kpi-tocheck').textContent = cs.to_check ?? 0;
          if ($('kpi-camps')) $('kpi-camps').textContent = parsedCache.camps.length ?? 0;
          if ($('bento-excel-rows')) $('bento-excel-rows').textContent = `${cs.total_scanned ?? 0} rows ready`;
          if ($('bento-tocheck-badge')) $('bento-tocheck-badge').textContent = `${cs.to_check ?? 0} to check`;
          const activeList = (state.camps && state.camps.length > 0) ? state.camps : cachedCamps;
          const cachedCamp = activeList.find(c => c.id === state.selectedCampId) || activeList[0];
          if (cachedCamp) {
            const pct = _computeCampProgressPct(cachedCamp);
            if ($('home-ring')) $('home-ring').style.setProperty('--p', pct);
            if ($('home-ring-pct')) $('home-ring-pct').textContent = `${pct}%`;
            if ($('home-camp-title')) $('home-camp-title').textContent = cachedCamp.name;
            if ($('home-camp-subtitle')) $('home-camp-subtitle').textContent = `${cachedCamp.total_scanned || 0} of ${cachedCamp.expected_records || 100} forms · Syncing…`;
          }
          _paintedFromCache = true;
        }
      }
    } catch (_) { }

    if (!_paintedFromCache && (!state.camps || state.camps.length === 0)) {
      if ($('kpi-scanned')) $('kpi-scanned').textContent = '…';
      if ($('kpi-tocheck')) $('kpi-tocheck').textContent = '…';
      if ($('kpi-camps')) $('kpi-camps').textContent = '…';
      if ($('home-camp-title')) $('home-camp-title').textContent = 'Syncing Cloud Data…';
      if ($('home-camp-subtitle')) $('home-camp-subtitle').textContent = 'Connecting to Supabase Cloud, please wait…';
    }

    // ── Fast path: single /api/dashboard call (camps + stats + records in parallel on backend)
    // Falls back to individual calls if the endpoint errors.
    let campsRes = [], statsRes = { total_camps: 0, total_scanned: 0, to_check: 0, reviewed: 0 };
    let statusRes = null, recordsRes = [];
    try {
      const [dashRes, _statusRes] = await Promise.all([
        api.getDashboard(50).catch(() => null),
        api.getStatus().catch(() => null)
      ]);
      statusRes = _statusRes;
      if (dashRes && (dashRes.camps || dashRes.stats)) {
        campsRes = Array.isArray(dashRes.camps) ? dashRes.camps : [];
        statsRes = dashRes.stats || statsRes;
        recordsRes = Array.isArray(dashRes.records) ? dashRes.records : [];
      } else {
        // Dashboard endpoint unavailable — fallback to individual calls
        const [c, s, r] = await Promise.all([
          api.getCamps().catch((e) => { if (e?.status === 403 && e?.data?.code === 'MISSING_TENANT_IDENTITY') missingTenantIdentity = true; return []; }),
          api.getStats().catch(() => ({ total_camps: 0, total_scanned: 0, to_check: 0, reviewed: 0 })),
          api.getRecords(null, null).catch(() => [])
        ]);
        campsRes = c; statsRes = s; recordsRes = r;
      }
    } catch (_dashErr) {
      // Full fallback
      const [c, s, r] = await Promise.all([
        api.getCamps().catch((e) => { if (e?.status === 403 && e?.data?.code === 'MISSING_TENANT_IDENTITY') missingTenantIdentity = true; return []; }),
        api.getStats().catch(() => ({ total_camps: 0, total_scanned: 0, to_check: 0, reviewed: 0 })),
        api.getRecords(null, null).catch(() => [])
      ]);
      campsRes = c; statsRes = s; recordsRes = r;
    }

    if (missingTenantIdentity && !state._onboardingPromptShown && localStorage.getItem('auth_token') && state.currentScreen === 'home') {
      state._onboardingPromptShown = true;
      toast('Join or create a community workspace to start screening.', true);
      if (typeof openCommunityModal === 'function') {
        openCommunityModal();
      }
    }

    state.camps = Array.isArray(campsRes) ? campsRes : [];
    state.stats = statsRes || {};
    state.records = Array.isArray(recordsRes) ? recordsRes : [];

    // Persist lightweight dashboard snapshot for instant 0ms paint on next app open
    try {
      localStorage.setItem(_commCacheKey, JSON.stringify({
        camps: state.camps,
        stats: state.stats,
        ts: Date.now()
      }));
    } catch (_) { }

    if (!state.selectedCampId && state.camps.length > 0) {
      state.selectedCampId = state.camps[0].id;
    }

    // Subscribe to live camp updates if community and camp are active (notifications updated inside throttled handler)
    const activeCommunityId = localStorage.getItem('clinic_community_id');
    if (state.selectedCampId && activeCommunityId) {
      realtimeManager.subscribeToCamp(state.selectedCampId, activeCommunityId);
    }
    loadAdminNotifications();

    // Update AI Indicator Chip & Telemetry Engine Badge
    const aiChip = $('ai-chip');
    if (statusRes) {
      if (typeof statusRes.demo_mode === 'boolean') {
        window.SERVER_DEMO_MODE = statusRes.demo_mode;
        applyDemoModeUI();
      }
      state.aiProvider = statusRes.ai_provider || 'Vision AI';
      const engineBadge = $('telemetry-engine-badge');
      if (engineBadge) {
        engineBadge.textContent = `${state.aiProvider} · Ready`;
      }
    }
    if (aiChip && statusRes) {
      aiChip.textContent = statusRes.ai_configured ? `● ${statusRes.ai_provider || 'Vision AI'}` : '○ Vision AI: Manual Mode';
      aiChip.style.background = statusRes.ai_configured ? 'var(--ok)' : 'var(--mist)';
      aiChip.style.color = statusRes.ai_configured ? 'var(--teal2)' : 'var(--mute)';
    }

    // Update KPI Tiles
    const scannedCount = state.stats.total_scanned ?? 0;
    const toCheckCount = state.stats.to_check ?? 0;
    const reviewedCount = state.stats.reviewed ?? 0;
    const campsCount = state.camps.length ?? 0;

    if ($('kpi-scanned')) $('kpi-scanned').textContent = scannedCount;
    if ($('kpi-tocheck')) $('kpi-tocheck').textContent = toCheckCount;
    if ($('bento-tocheck-badge')) $('bento-tocheck-badge').textContent = `${toCheckCount} to check`;
    if ($('pulse-attention-dot')) $('pulse-attention-dot').style.display = toCheckCount > 0 ? 'inline-block' : 'none';
    if ($('kpi-verified')) $('kpi-verified').textContent = reviewedCount;
    if ($('kpi-camps')) $('kpi-camps').textContent = campsCount;
    if ($('bento-excel-rows')) $('bento-excel-rows').textContent = `${scannedCount} rows ready`;

    // Update Active Camp Hero Card
    const activeCamp = state.camps.find(c => c.id === state.selectedCampId) || (state.camps.length > 0 ? state.camps[0] : null);
    if (activeCamp) {
      const pct = _computeCampProgressPct(activeCamp);
      const ring = $('home-ring');
      if (ring) ring.style.setProperty('--p', pct);
      if ($('home-ring-pct')) $('home-ring-pct').textContent = `${pct}%`;
      if ($('home-camp-title')) $('home-camp-title').textContent = activeCamp.name;
      if ($('home-camp-subtitle')) {
        const campDate = _formatCampDateLabel(activeCamp);
        $('home-camp-subtitle').textContent = `${activeCamp.total_scanned || 0} of ${activeCamp.expected_records || 100} forms${campDate ? ` · ${campDate}` : ''}`;
      }
      if ($('home-camp-status-badge')) $('home-camp-status-badge').textContent = '● Active Camp';
    } else {
      const ring = $('home-ring');
      if (ring) ring.style.setProperty('--p', 0);
      if ($('home-ring-pct')) $('home-ring-pct').textContent = '0%';
      if ($('home-camp-title')) $('home-camp-title').textContent = 'No Active Camp Selected';
      if ($('home-camp-subtitle')) $('home-camp-subtitle').textContent = 'Tap to create or register a camp';
      if ($('home-camp-status-badge')) $('home-camp-status-badge').textContent = '○ Standby';
    }

    // Render Health Camps List
    renderCampsList();

    // Render Recent Records List
    renderRecentRecords();

    // Rule 4.7: Apply Role-Based Screen & Navigation Layout
    applyRoleBasedUI();

  } catch (err) {
    console.error('Error refreshing home data:', err);
  }
}

function _computeCampProgressPct(camp) {
  if (!camp) return 0;
  const raw = camp.progress_pct ?? camp.percent_complete;
  if (raw !== undefined && raw !== null && raw !== '' && Number.isFinite(Number(raw))) {
    return Math.min(100, Math.max(0, Math.round(Number(raw))));
  }
  const scanned = Number(camp.total_scanned || 0);
  const expected = Number(camp.expected_records || 100);
  return expected > 0 ? Math.min(100, Math.max(0, Math.round((scanned / expected) * 100))) : 0;
}

function _formatCampDateLabel(camp) {
  if (!camp) return '';
  const d = camp.date_str ? String(camp.date_str).trim() : '';
  if (d && d.toLowerCase() !== 'null' && d.toLowerCase() !== 'undefined') return d;
  const created = camp.created_at ? String(camp.created_at).slice(0, 10) : '';
  return created || '';
}

export function getCurrentUserRole() {
  const token = localStorage.getItem('auth_token');
  if (!token) return null;
  try {
    const parts = token.split('.');
    if (parts.length === 3) {
      const b64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
      const pad = b64.length % 4 ? '='.repeat(4 - (b64.length % 4)) : '';
      const payload = JSON.parse(atob(b64 + pad));
      const role = (payload.app_metadata?.role || payload.app_role || (payload.role !== 'authenticated' ? payload.role : '') || '').toLowerCase().trim();
      if (role === 'worker') return 'worker';
      if (role === 'community_admin' || role === 'admin' || role === 'doctor') return 'community_admin';
    }
  } catch (e) { }
  const fallback = (
    state.userRole ||
    state.user?.role ||
    state.doctorProfile?.community_role ||
    state.activeCommunity?.role ||
    localStorage.getItem('clinic_community_role') ||
    ''
  ).toLowerCase().trim();
  if (fallback === 'worker') return 'worker';
  if (fallback === 'community_admin' || fallback === 'admin' || fallback === 'doctor') return 'community_admin';
  return null;
}

export function applyRoleBasedUI() {
  const role = getCurrentUserRole();
  const isWorker = role === 'worker';
  const isAdmin = role === 'community_admin';

  // Home Screen toggling (Rule 4.7)
  const workerSection = $('worker-home-section');
  const doctorSection = $('doctor-home-section');
  if (workerSection && doctorSection) {
    if (isWorker) {
      workerSection.style.display = 'block';
      doctorSection.style.display = 'none';

      const activeWorkerCamp = (state.camps || []).find(c => c.id === state.selectedCampId) || (state.camps || [])[0] || null;
      const campBadgeEl = $('worker-joined-camp-badge');
      const scanBtnEl = $('worker-large-scan-btn');
      const joinCampWrapEl = $('worker-join-camp-wrap');
      if (campBadgeEl) {
        if (activeWorkerCamp) {
          campBadgeEl.textContent = `Camp: ${activeWorkerCamp.name}${activeWorkerCamp.camp_code ? ` (${activeWorkerCamp.camp_code})` : ''}`;
          campBadgeEl.style.background = 'rgba(255,255,255,0.22)';
        } else {
          campBadgeEl.textContent = 'No camp joined — tap Join Camp via Code below';
          campBadgeEl.style.background = 'rgba(254,243,199,0.25)';
        }
      }
      if (joinCampWrapEl) {
        joinCampWrapEl.style.display = activeWorkerCamp ? 'none' : 'block';
      }
      if (scanBtnEl) {
        scanBtnEl.onclick = activeWorkerCamp ? () => window.app.startScan() : () => window.app.openWorkerJoinCampModal();
      }

      const todayIso = new Date().toISOString().slice(0, 10);
      const myRecords = (state.records || []);
      const myToday = myRecords.filter(r => (r.created_at || '').slice(0, 10) === todayIso);
      const retakes = myRecords.filter(r => r.status === 'failed' || (r.quality_warning_bypassed && r.quality_warning_bypassed.length > 0));

      if ($('worker-my-scans-count')) $('worker-my-scans-count').textContent = myToday.length;
      if ($('worker-retake-count')) $('worker-retake-count').textContent = retakes.length;
      if ($('worker-retake-sub')) $('worker-retake-sub').textContent = `${retakes.length} pending`;
      if ($('worker-total-scans-tile')) $('worker-total-scans-tile').textContent = `${myRecords.length} ${myRecords.length === 1 ? 'Scan' : 'Scans'}`;
      if ($('worker-camp-tile-name')) $('worker-camp-tile-name').textContent = activeWorkerCamp ? activeWorkerCamp.name : 'No Camp';
      if ($('worker-camp-tile-sub')) $('worker-camp-tile-sub').textContent = activeWorkerCamp?.camp_code || 'Tap to join';

      const retakeList = $('worker-retake-list');
      if (retakeList) {
        if (retakes.length === 0) {
          retakeList.innerHTML = `
            <div style="padding:14px;text-align:center;color:#065F46;background:#ECFDF5;border-radius:14px;border:1px solid #A7F3D0;font-size:13px;font-weight:600;">
              ✓ All captured scans are clear — no retakes needed
            </div>
          `;
        } else {
          retakeList.innerHTML = retakes.map(r => `
            <div style="padding:12px 14px;background:#FFFBEB;border:1px solid #FDE68A;border-radius:12px;display:flex;justify-content:space-between;align-items:center;">
              <div>
                <b style="font-size:14px;color:#92400E;display:block;">${escapeHtml(r.person_name || 'Patient')}</b>
                <small style="color:#B45309;font-size:11px;">Flagged for blur / clarity issue</small>
              </div>
              <button class="btn" style="width:auto;padding:6px 12px;font-size:12px;background:#D97706;" onclick="window.app.retakeFromRecord('${escapeHtml(r.id || '')}')">Retake Scan</button>
            </div>
          `).join('');
        }
      }

      const recentList = $('worker-recent-scans-list');
      if (recentList) {
        if (myRecords.length === 0) {
          recentList.innerHTML = `
            <div style="padding:16px;text-align:center;color:var(--mute);background:#fff;border-radius:14px;border:1px dashed var(--line);font-size:13px;">
              No scans yet in this shift. Tap <b>Scan Patient Document</b> above to start.
            </div>
          `;
        } else {
          recentList.innerHTML = myRecords.slice(0, 3).map(r => {
            const isRev = r.status === 'reviewed' || r.status === 'approved';
            const badgeBg = isRev ? '#ECFDF5' : '#FEF3C7';
            const badgeFg = isRev ? '#065F46' : '#92400E';
            const badgeLbl = isRev ? 'Approved' : 'To Check';
            return `
              <div onclick="window.app.go('records')" style="padding:12px 14px;background:#fff;border:1px solid var(--line);border-radius:14px;display:flex;justify-content:space-between;align-items:center;cursor:pointer;">
                <div>
                  <b style="font-size:13.5px;color:var(--ink);display:block;">${escapeHtml(r.person_name || 'Unnamed Patient')}</b>
                  <small style="color:var(--mute);font-size:11px;">${escapeHtml((r.created_at || '').slice(0, 10) || 'Today')}</small>
                </div>
                <span style="background:${badgeBg};color:${badgeFg};font-size:11px;font-weight:700;padding:4px 9px;border-radius:999px;">${badgeLbl}</span>
              </div>
            `;
          }).join('');
        }
      }
    } else {
      workerSection.style.display = 'none';
      doctorSection.style.display = 'block';
    }
  }

  // Navigation icons
  ['nav-btn-analytics', 'nav-btn-analytics-2', 'nav-btn-analytics-3', 'nav-btn-analytics-4', 'nav-btn-analytics-5'].forEach(id => {
    const el = $(id);
    if (el) el.style.display = isWorker ? 'none' : '';
  });

  // Home header admin buttons (PIN lock & Admin notifications)
  document.querySelectorAll('.admin-only-header').forEach(el => {
    el.style.display = isAdmin ? 'inline-flex' : 'none';
  });

  // Records screen role labels & Excel/High-Risk gating
  const excelTopBtn = $('records-top-excel-btn');
  if (excelTopBtn) excelTopBtn.style.setProperty('display', isWorker ? 'none' : 'inline-flex', 'important');
  if ($('rf-highrisk')) $('rf-highrisk').style.display = isWorker ? 'none' : '';
  if ($('records-screen-title')) $('records-screen-title').textContent = isWorker ? 'My Scanned Records' : 'Organization Patient Records';
  if ($('rf-all')) $('rf-all').textContent = isWorker ? 'My Scans' : 'All Records';

  // Review screen role title
  if ($('review-title')) $('review-title').textContent = isWorker ? 'Field Intake Verification' : 'Admin Verification';

  // Settings / Profile screen role layout
  if ($('settings-screen-title')) $('settings-screen-title').textContent = isWorker ? 'Field Worker Profile' : 'Admin Profile & System';
  const workerCampCard = $('settings-worker-camp-card');
  if (workerCampCard) {
    workerCampCard.style.display = isWorker ? 'block' : 'none';
    if (isWorker) {
      const wCamp = (state.camps || []).find(c => c.id === state.selectedCampId) || (state.camps || [])[0] || null;
      if ($('settings-worker-camp-name')) $('settings-worker-camp-name').textContent = wCamp ? wCamp.name : 'No Camp Joined';
      if ($('settings-worker-camp-code')) $('settings-worker-camp-code').textContent = wCamp?.camp_code ? `Camp Code: ${wCamp.camp_code}` : 'Tap Join Camp via Code to connect';
      if ($('settings-worker-join-btn-label')) $('settings-worker-join-btn-label').textContent = wCamp ? 'Switch Camp' : 'Join Camp via Code';
    }
  }

  // Admin settings & review sections
  document.querySelectorAll('.admin-only-section, #settings-admin-billing, #settings-admin-community').forEach(el => {
    el.style.display = isAdmin ? '' : 'none';
  });

  // Worker-only profile sections (e.g. Worker Password setup)
  document.querySelectorAll('.worker-only-section').forEach(el => {
    el.style.display = isWorker ? 'block' : 'none';
  });
  if (isWorker) {
    const uname = state.doctorName || localStorage.getItem('clinic_doctor_name') || 'Field Worker';
    if ($('worker-profile-username')) $('worker-profile-username').textContent = `Username: ${uname}`;
    const hasPw = state.user?.has_password || state.doctorProfile?.has_password || localStorage.getItem('clinic_worker_has_password') === '1';
    if ($('worker-profile-pass-status')) {
      $('worker-profile-pass-status').textContent = hasPw ? 'Password Set ✓' : 'Not Set';
      $('worker-profile-pass-status').style.background = hasPw ? '#ECFDF5' : '#FEF3C7';
      $('worker-profile-pass-status').style.color = hasPw ? '#065F46' : '#92400E';
    }
  }
}

function renderCampsList() {
  const container = $('camps-list');
  if (!container) return;

  if (state.camps.length === 0) {
    container.innerHTML = `
      <div style="padding:22px;text-align:center;color:var(--mute);background:#fff;border-radius:18px;border:1.5px dashed var(--line);">
        <p style="font-weight:700;margin-bottom:6px;color:var(--ink);font-size:15px;">No Organizations / Clubs Created</p>
        <p style="font-size:13px;color:var(--mute);margin-bottom:14px;">Set up a club, committee, or school to maintain its dedicated Excel records.</p>
        <button class="btn" style="width:auto;display:inline-block;padding:9px 18px;font-size:13px;" onclick="window.app.openNewCampModal()">+ Create Organization / Club</button>
      </div>
    `;
    return;
  }

  container.innerHTML = state.camps.map(c => {
    const isSelected = c.id === state.selectedCampId;
    const pct = _computeCampProgressPct(c);
    const campCode = c.camp_code || '';
    const codeBadge = campCode
      ? `<button type="button" onclick="event.stopPropagation();navigator.clipboard?.writeText('${escapeHtml(campCode)}');window.app?.toast?.('Copied camp code ${escapeHtml(campCode)}');" style="font-size:10.5px;font-weight:800;letter-spacing:0.8px;color:#0F766E;background:#CCFBF1;border:1px solid #99F6E4;padding:2px 8px;border-radius:6px;cursor:pointer;" title="Tap to copy Camp Code for Field Workers">Code: ${escapeHtml(campCode)} 📋</button>`
      : '';
    return `
      <div class="camp ${isSelected ? 'sel' : ''}">
        <div class="r" style="align-items:flex-start;cursor:pointer;" onclick="window.app.openCampRecords('${c.id}')">
          <div style="flex:1;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px;">
              <span style="font-size:10.5px;font-weight:700;text-transform:uppercase;color:var(--teal);letter-spacing:0.5px;background:rgba(216,27,96,0.08);padding:3px 8px;border-radius:6px;">Club / Committee</span>
              ${codeBadge}
              <small>${escapeHtml(c.date_str || 'Today')}</small>
            </div>
            <b style="font-size:16px;color:var(--ink);display:block;">${escapeHtml(c.name)}</b>
            <small style="color:var(--mute);margin-top:3px;display:block;">
              <b>${c.total_scanned || 0}</b> records filed${c.to_check ? ` · <span style="color:#B45309;font-weight:700;">${c.to_check} to check</span>` : ''}${c.reviewed ? ` · <span style="color:#059669;font-weight:700;">${c.reviewed} approved</span>` : ''}
            </small>
          </div>
        </div>

        <div class="pb" style="margin:10px 0 12px;"><i style="width:${pct}%;"></i></div>

        <!-- Dedicated Organization Action Buttons -->
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;border-top:1px solid rgba(0,0,0,0.05);padding-top:10px;">
          <button class="btn btn-excel" style="flex:1;min-width:140px;padding:7px 10px;font-size:12px;border-radius:10px;" onclick="event.stopPropagation();window.app.exportCampExcel('${c.id}')" title="Download Excel for this Organization">
            <svg viewBox="0 0 24 24" style="width:14px;height:14px;fill:currentColor;"><path d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z"/></svg>
            Download Club Excel (.xlsx)
          </button>
          <button class="btn ghost" style="width:auto;padding:7px 12px;font-size:12px;border-radius:10px;" onclick="event.stopPropagation();window.app.openCampRecords('${c.id}')">
            📁 View Records (${c.total_scanned || 0})
          </button>
          <button class="btn ghost" style="width:auto;padding:7px 12px;font-size:12px;border-radius:10px;color:var(--teal);border-color:var(--teal);" onclick="event.stopPropagation();window.app.scanForCamp('${c.id}')" title="Scan new document directly into this club">
            📷 Scan Here
          </button>
          ${getCurrentUserRole() === 'community_admin' ? `<button class="btn ghost" style="width:auto;padding:7px 10px;font-size:12px;border-radius:10px;color:#DC2626;border-color:#FECACA;" onclick="event.stopPropagation();window.app.deleteCampCard('${c.id}')" title="Delete this camp (must have 0 records)">🗑️ Delete</button>` : ''}
        </div>
      </div>
    `;
  }).join('');
}

export function openCampRecords(campId) {
  state.selectedCampId = campId;
  const activeCommunityId = localStorage.getItem('clinic_community_id');
  if (activeCommunityId) {
    realtimeManager.subscribeToCamp(campId, activeCommunityId);
  }
  go('records');
  const orgFilter = $('records-org-filter');
  if (orgFilter) orgFilter.value = campId;
  filterRecords();
}

export function scanForCamp(campId) {
  state.selectedCampId = campId;
  const c = state.camps.find(x => x.id === campId);
  if (c) toast(`Scanning into: ${c.name}`);
  startScan();
}

export async function deleteCampCard(campId) {
  const c = (state.camps || []).find(x => x.id === campId);
  const name = c ? c.name : 'this camp';
  if ((c?.total_scanned || 0) > 0) {
    toast(`Cannot delete "${name}" while it has ${c.total_scanned} record(s). Erase records first.`, true);
    return;
  }
  if (!confirm(`Delete "${name}"? This cannot be undone.`)) return;
  try {
    await api.deleteCamp(campId);
    state.camps = (state.camps || []).filter(x => x.id !== campId);
    if (state.selectedCampId === campId) {
      state.selectedCampId = state.camps[0]?.id || null;
    }
    toast(`Deleted "${name}"`);
    await initApp();
  } catch (err) {
    const msg = err?.data?.message || err?.message || 'Failed to delete camp';
    toast(msg, true);
  }
}

export function selectActiveCamp(campId) {
  state.selectedCampId = campId;
  renderHome();
  const c = state.camps.find(x => x.id === campId);
  if (c) toast(`Active Club: ${c.name}`);
}

function renderRecentRecords() {
  const container = $('recent-records-list');
  if (!container) return;

  if (state.records.length === 0) {
    container.innerHTML = `
      <div style="padding:16px;text-align:center;color:var(--mute);background:#fff;border-radius:16px;border:1.5px dashed var(--line);">
        No scanned records yet. Tap the center camera button to scan!
      </div>
    `;
    return;
  }

  const tagStyle = {
    approved: ['Approved', 'tag'],
    reviewed: ['Approved', 'tag'],
    needs_review: ['To check', 'tag w'],
    failed: ['Failed', 'tag err']
  };

  const recent = state.records.slice(0, 6);
  container.innerHTML = recent.map(r => {
    const initials = (r.person_name || 'U').charAt(0).toUpperCase();
    const tagInfo = tagStyle[r.status] || ['Reading…', 'tag r'];
    const timeStr = formatRelativeTime(r.created_at);
    return `
      <div class="rec" onclick="window.app.openReview('${r.id}')">
        <span class="a">${initials}</span>
        <div>
          <b>${escapeHtml(r.person_name || 'Unknown Patient')}</b><br>
          <small>${escapeHtml(r.camp_name || 'Clinic Camp')} · ${timeStr}</small>
        </div>
        <span class="${tagInfo[1]}">${tagInfo[0]}</span>
      </div>
    `;
  }).join('');
}

export function openCampPicker() {
  openNewCampModal();
}

// ==========================================================================
// Native Android ML Kit Document Scanner Bridge
// ==========================================================================

export function isReactNativeApp() {
  return Boolean(window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function');
}

export function base64ToBlob(base64Data, contentType = 'image/jpeg') {
  if (!base64Data) return null;
  const clean = base64Data.replace(/^data:image\/\w+;base64,/, '').trim();
  const byteCharacters = atob(clean);
  const byteNumbers = new Uint8Array(byteCharacters.length);
  for (let i = 0; i < byteCharacters.length; i++) {
    byteNumbers[i] = byteCharacters.charCodeAt(i);
  }
  return new Blob([byteNumbers], { type: contentType });
}

let lastHandledScanId = null;

export function handleNativeScanMessage(msg) {
  if (!msg || typeof msg !== 'object') return;

  // Deduplicate messages by scanId to ensure idempotency across window/document listeners
  if (msg.scanId && msg.scanId === lastHandledScanId) {
    return;
  }
  if (msg.scanId) {
    lastHandledScanId = msg.scanId;
  }

  const sc = getScannerInstance();

  if (msg.type === 'NATIVE_SCAN_CANCELLED') {
    toast('Scanner closed');
    const wasReviewRetake = state.currentScreen === 'review' && state.activeRecord;
    state.retakeTargetPage = null;
    if (wasReviewRetake) {
      return;
    }
    if (state.currentScreen === 'scan' || state.currentScreen === 'pairs') {
      if (state.pageBlobs && (state.pageBlobs[0] || state.pageBlobs[1])) {
        proceedToPairsScreen();
      } else {
        go('home');
      }
    }
    return;
  }

  if (msg.type === 'NATIVE_SCAN_ERROR') {
    toast(`Scanner error: ${msg.error || 'Failed to scan document'}`, true);
    return;
  }

  if (msg.type === 'NATIVE_SCAN_SUCCESS') {
    const images = Array.isArray(msg.images) ? msg.images : [];
    if (images.length === 0) {
      toast('No document captured', true);
      return;
    }

    const targetIdx = (msg.targetPageIndex !== undefined && msg.targetPageIndex !== null)
      ? Number(msg.targetPageIndex)
      : null;

    if (targetIdx === 0 || targetIdx === 1) {
      // Single-page retake / replace mode
      // Release existing object URL to prevent memory leaks
      if (state.pageUrls && state.pageUrls[targetIdx]) {
        try { URL.revokeObjectURL(state.pageUrls[targetIdx]); } catch (_) { }
      }

      const rawBase64 = images[0];
      const blob = base64ToBlob(rawBase64, 'image/jpeg');
      const url = URL.createObjectURL(blob);
      const filename = `page_${targetIdx + 1}_retake_${Date.now()}.jpg`;

      sc.setPageImage(targetIdx, blob, url, filename);
      state.pageBlobs[targetIdx] = blob;
      state.pageUrls[targetIdx] = url;
      if (!state.clientPageQualities) state.clientPageQualities = [null, null];
      state.clientPageQualities[targetIdx] = { ok: true, blur_score: 95 };

      toast(`✅ Page ${targetIdx + 1} updated!`);

      state.retakeTargetPage = null;
      proceedToPairsScreen();
      if (!state.pageBlobs[0] || !state.pageBlobs[1]) {
        const nextIdx = targetIdx === 0 ? 1 : 0;
        state.currentScanPage = nextIdx;
        sc.currentPage = nextIdx;
        toast(`✅ Page ${targetIdx + 1} updated! Please tap Scan Page ${nextIdx + 1}.`);
      }
    } else {
      // Full document scan mode (targetPageIndex === null)
      // Release any previously allocated object URLs
      if (state.pageUrls) {
        if (state.pageUrls[0]) { try { URL.revokeObjectURL(state.pageUrls[0]); } catch (_) { } }
        if (state.pageUrls[1]) { try { URL.revokeObjectURL(state.pageUrls[1]); } catch (_) { } }
      }

      if (images.length >= 2) {
        const blob1 = base64ToBlob(images[0], 'image/jpeg');
        const url1 = URL.createObjectURL(blob1);
        const blob2 = base64ToBlob(images[1], 'image/jpeg');
        const url2 = URL.createObjectURL(blob2);

        sc.setPageImage(0, blob1, url1, `page_1_scan_${Date.now()}.jpg`);
        state.pageBlobs[0] = blob1;
        state.pageUrls[0] = url1;

        sc.setPageImage(1, blob2, url2, `page_2_scan_${Date.now()}.jpg`);
        state.pageBlobs[1] = blob2;
        state.pageUrls[1] = url2;

        if (!state.clientPageQualities) state.clientPageQualities = [null, null];
        state.clientPageQualities[0] = { ok: true, blur_score: 95 };
        state.clientPageQualities[1] = { ok: true, blur_score: 95 };

        state.retakeTargetPage = null;
        toast('✅ Both pages scanned! Verifying layout…');
        proceedToPairsScreen();
      } else {
        const blob1 = base64ToBlob(images[0], 'image/jpeg');
        const url1 = URL.createObjectURL(blob1);

        sc.setPageImage(0, blob1, url1, `page_1_scan_${Date.now()}.jpg`);
        state.pageBlobs[0] = blob1;
        state.pageUrls[0] = url1;
        if (!state.pageBlobs[1]) {
          state.pageBlobs[1] = null;
          state.pageUrls[1] = null;
        }

        if (!state.clientPageQualities) state.clientPageQualities = [null, null];
        state.clientPageQualities[0] = { ok: true, blur_score: 95 };

        state.currentScanPage = 1;
        sc.currentPage = 1;
        state.retakeTargetPage = null;
        proceedToPairsScreen();
        toast('✅ Page 1 captured! Tap "Scan Page 2" to capture the second page.');
      }
    }
  }
}

// Global hooks & event listeners for Android WebView bridge
window.handleNativeScanMessage = handleNativeScanMessage;

export function parseAuthCallbackParams(url) {
  const params = {};
  if (!url || typeof url !== 'string') return params;
  try {
    const hashIndex = url.indexOf('#');
    if (hashIndex !== -1) {
      const hashPart = url.substring(hashIndex + 1);
      const sp = new URLSearchParams(hashPart);
      for (const [k, v] of sp.entries()) {
        params[k] = v;
      }
    }
    const qIndex = url.indexOf('?');
    if (qIndex !== -1) {
      const end = hashIndex !== -1 && hashIndex > qIndex ? hashIndex : url.length;
      const qPart = url.substring(qIndex + 1, end);
      const sp = new URLSearchParams(qPart);
      for (const [k, v] of sp.entries()) {
        if (!params[k]) params[k] = v;
      }
    }
  } catch (e) {
    console.warn('[AUTH] Error parsing callback url params');
  }
  return params;
}

export function handleAuthDeepLink(url) {
  if (!url || typeof url !== 'string') return;
  // Strictly allow ink2insight://auth scheme, standard auth callbacks, or current/local origin callbacks with auth payload
  const isDeepLink = url.startsWith('ink2insight://auth') || url.includes('/auth/callback');
  const currentOrigin = (typeof window !== 'undefined' && window.location && window.location.origin) ? window.location.origin : '';
  const isAllowedWeb = (currentOrigin && url.startsWith(currentOrigin)) || url.startsWith('http://127.0.0.1:5001') || url.startsWith('http://localhost:5001') || url.startsWith('http://localhost:3000');
  const hasAuthPayload = url.includes('access_token=') || url.includes('type=recovery') || url.includes('type=signup') || url.includes('error=');
  if (!isDeepLink && !(isAllowedWeb && hasAuthPayload)) {
    return;
  }

  const params = parseAuthCallbackParams(url);
  const type = (params.type || '').toLowerCase();
  const error = params.error || params.error_code;
  const errorDesc = params.error_description;

  // Masked logging - prevent token exposure in logs (Requirement 10)
  console.log(`[AUTH] Deep-link received. Type: ${type || 'unknown'}, HasToken: ${Boolean(params.access_token)}, HasError: ${Boolean(error)}`);

  // 1. Handle error cases (expired, invalid, revoked, rate limited)
  if (error || errorDesc) {
    let userMsg = 'Authentication link is invalid or has expired. Please request a new link.';
    if (error === 'access_denied' || (errorDesc && errorDesc.toLowerCase().includes('expired'))) {
      userMsg = 'This verification or password recovery link has expired. Please request a new one.';
    } else if (errorDesc) {
      userMsg = decodeURIComponent(errorDesc).replace(/\+/g, ' ');
    }
    toast(userMsg, true);
    go('login');
    return;
  }

  // 2. Handle Email Verification Success (type=signup or type=email_change)
  if (type === 'signup' || type === 'email_change') {
    toast('Email verified successfully! You may now sign in.');
    go('login');
    return;
  }

  // 3. Handle Password Recovery (type=recovery)
  if (type === 'recovery') {
    if (!params.access_token) {
      toast('Password recovery token missing or invalid. Please request a new link.', true);
      go('login');
      return;
    }
    state.recoveryAccessToken = params.access_token;
    const errEl = $('reset-password-error');
    if (errEl) {
      errEl.style.display = 'none';
      errEl.textContent = '';
    }
    if ($('reset-new-password')) $('reset-new-password').value = '';
    if ($('reset-confirm-password')) $('reset-confirm-password').value = '';
    go('reset-password');
    toast('Recovery link verified! Please set your new password.');
    return;
  }

  // 4. Default / Fallback token authentication
  if (params.access_token) {
    if (state.currentScreen === 'reset-password' || url.includes('type=recovery')) {
      state.recoveryAccessToken = params.access_token;
      go('reset-password');
      toast('Recovery link verified! Please set your new password.');
    } else {
      toast('Authentication link confirmed.');
      go('login');
    }
  }
}
window.handleAuthDeepLink = handleAuthDeepLink;

export function handleHardwareBack() {
  // 1. Close topmost open modal or overlay if any
  const modals = Array.from(document.querySelectorAll('.modal, .ov:not(#extraction-loading-overlay)'));
  for (let i = modals.length - 1; i >= 0; i--) {
    const m = modals[i];
    if (m.classList.contains('on') || (m.style && m.style.display && m.style.display !== 'none')) {
      m.classList.remove('on');
      m.style.display = m.classList.contains('ov') ? '' : 'none';
      return true;
    }
  }
  // 2. Pop internal screen history or leave scan/pairs/review safely
  const cur = state.currentScreen;
  if ((state.screenHistory && state.screenHistory.length > 0) ||
    ['scan', 'pairs', 'review', 'records', 'analytics', 'settings', 'export'].includes(cur)) {
    goBack();
    return true;
  }
  return false;
}

function _onNativeBridgeMessage(event) {
  try {
    const data = typeof event.data === 'string' ? JSON.parse(event.data) : event.data;
    if (data && data.type && data.type.startsWith('NATIVE_SCAN_')) {
      handleNativeScanMessage(data);
    } else if (data && data.type === 'AUTH_DEEP_LINK' && data.url) {
      handleAuthDeepLink(data.url);
    } else if (data && data.type === 'HARDWARE_BACK') {
      const handled = handleHardwareBack();
      if (window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function') {
        window.ReactNativeWebView.postMessage(JSON.stringify({ type: 'HARDWARE_BACK_RESULT', handled, requestId: data.requestId }));
      }
    }
  } catch (_) { }
}

window.addEventListener('message', _onNativeBridgeMessage);
document.addEventListener('message', _onNativeBridgeMessage);

// ==========================================================================
// 4. Real Camera Scanner & Synthetic Fallbacks
// ==========================================================================

function getScannerInstance() {
  if (!scanner) {
    scanner = new DocumentScanner({
      videoEl: $('camera-video'),
      canvasEl: $('capture-canvas'),
      onStateChanged: stateObj => {
        const torchBtn = $('btn-toggle-torch');
        if (torchBtn) {
          if (stateObj.torchSupported !== undefined) {
            torchBtn.style.display = stateObj.torchSupported ? 'inline-flex' : 'none';
          }
          if (stateObj.torchOn !== undefined) {
            const torchTxt = $('torch-btn-text');
            if (torchTxt) torchTxt.textContent = stateObj.torchOn ? 'Torch Off' : 'Torch';
            torchBtn.style.background = stateObj.torchOn ? '#FEF3C7' : '';
            torchBtn.style.color = stateObj.torchOn ? '#D97706' : '';
          }
        }
      },
      onThumbnailsUpdated: pages => {
        const t1 = $('t1');
        const t2 = $('t2');
        if (t1) {
          if (pages[0] && pages[0].url) {
            t1.style.backgroundImage = `url('${pages[0].url}')`;
            t1.classList.add('f');
          } else {
            t1.style.backgroundImage = 'none';
            t1.classList.remove('f');
          }
        }
        if (t2) {
          if (pages[1] && pages[1].url) {
            t2.style.backgroundImage = `url('${pages[1].url}')`;
            t2.classList.add('f');
          } else {
            t2.style.backgroundImage = 'none';
            t2.classList.remove('f');
          }
        }
      }
    });
  }
  return scanner;
}

export async function toggleTorch() {
  const sc = getScannerInstance();
  const isOn = await sc.toggleTorch();
  const btn = $('btn-toggle-torch');
  if (btn) {
    btn.innerHTML = isOn
      ? '<svg viewBox="0 0 24 24" style="width:18px;height:18px;fill:#F59E0B;"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg> Torch On'
      : '<svg viewBox="0 0 24 24" style="width:18px;height:18px;"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg> Torch';
    btn.style.color = isOn ? '#D97706' : 'var(--mute)';
  }
  toast(isOn ? 'Torch turned ON 🔦' : 'Torch turned OFF');
}

export function updateQualityDebugOnScreen(p1Client, p1Server, p2Client, p2Server) {
  const isDebug = typeof window !== 'undefined' && (new URLSearchParams(window.location.search).get('debug') === '1');
  if (!isDebug) return;

  let pill = $('debug-quality-pill');
  if (!pill && typeof document !== 'undefined') {
    pill = document.createElement('div');
    pill.id = 'debug-quality-pill';
    pill.style.cssText = 'position:fixed;bottom:14px;left:14px;z-index:999999;background:rgba(15,23,42,0.94);color:#34D399;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11.5px;padding:8px 12px;border-radius:8px;border:1.5px solid #10B981;box-shadow:0 10px 25px rgba(0,0,0,0.5);max-width:92vw;pointer-events:none;line-height:1.4;';
    document.body.appendChild(pill);
  }
  if (pill) {
    pill.textContent = `🔍 [DEBUG ?debug=1] Blur Scores: P1 Client: ${p1Client ?? 'N/A'} | Server: ${p1Server ?? 'N/A'} ── P2 Client: ${p2Client ?? 'N/A'} | Server: ${p2Server ?? 'N/A'}`;
    pill.style.display = 'block';
  }

  const modalDebug = $('quality-debug-scores');
  if (modalDebug) {
    modalDebug.textContent = `🔍 [DEBUG ?debug=1] P1 (Client: ${p1Client ?? 'N/A'}, Server: ${p1Server ?? 'N/A'}) · P2 (Client: ${p2Client ?? 'N/A'}, Server: ${p2Server ?? 'N/A'})`;
    modalDebug.style.display = 'block';
  }

  const settingsCard = $('settings-debug-quality-card');
  if (settingsCard) {
    const isDebug = typeof window !== 'undefined' && (new URLSearchParams(window.location.search).get('debug') === '1');
    if (isDebug) {
      settingsCard.style.display = 'block';
      const cEl = $('settings-debug-client-sharpness');
      const sEl = $('settings-debug-server-sharpness');
      if (cEl) cEl.textContent = `P1: ${p1Client ?? 'N/A'} · P2: ${p2Client ?? 'N/A'}`;
      if (sEl) sEl.textContent = `P1: ${p1Server ?? 'N/A'} · P2: ${p2Server ?? 'N/A'}`;
    } else {
      settingsCard.style.display = 'none';
    }
  }
}

export function showQualityAlertModal(quality, onProceed, onRetake) {
  state.lastQuality = quality;
  const modal = $('modal-quality-alert');
  const msgEl = $('quality-alert-message');
  const lumEl = $('quality-metric-lum');
  const sharpEl = $('quality-metric-sharp');
  const torchBtn = $('quality-torch-btn');

  if (msgEl) {
    if (quality.ok === null) {
      msgEl.textContent = 'Warning: Could not check this photo clarity. Retake if unsure.';
    } else {
      const issues = quality.issues && quality.issues.length ? quality.issues.join(' and ') : 'Low clarity detected';
      msgEl.textContent = `Warning: ${issues}. Text or vitals on the paper document may be unreadable for Vision AI.`;
    }
  }
  if (lumEl) lumEl.textContent = (quality.brightness !== undefined ? `${quality.brightness}` : (quality.avgLum !== undefined ? `${quality.avgLum}` : 'N/A')) + ' / 255';
  if (sharpEl) sharpEl.textContent = quality.blur_score !== undefined ? `${quality.blur_score}` : (quality.blurScore !== undefined ? `${quality.blurScore}` : 'N/A');

  // Show on-screen debug scores if ?debug=1
  const isDebug = typeof window !== 'undefined' && (new URLSearchParams(window.location.search).get('debug') === '1');
  const debugScoresEl = $('quality-debug-scores');
  if (debugScoresEl) {
    if (isDebug) {
      const cP1 = state.clientPageQualities?.[0]?.blur_score ?? 'N/A';
      const cP2 = state.clientPageQualities?.[1]?.blur_score ?? 'N/A';
      const sScore = quality.blur_score ?? quality.blurScore ?? 'N/A';
      debugScoresEl.textContent = `🔍 [DEBUG ?debug=1] Client P1: ${cP1} | P2: ${cP2} ── Current Evaluated: ${sScore}`;
      debugScoresEl.style.display = 'block';
    } else {
      debugScoresEl.style.display = 'none';
    }
  }

  const sc = getScannerInstance();
  if (torchBtn) {
    torchBtn.style.display = (sc && sc.isCameraActive) ? 'inline-block' : 'none';
  }

  window._proceedQualityCallback = onProceed;
  window._retakeQualityCallback = onRetake;

  if (modal) modal.style.display = 'flex';
}

export function retryCaptureFromAlert() {
  const modal = $('modal-quality-alert');
  if (modal) modal.style.display = 'none';
  if (window._retakeQualityCallback) {
    const cb = window._retakeQualityCallback;
    window._retakeQualityCallback = null;
    cb();
  }
}

export async function turnOnTorchAndRetake() {
  const sc = getScannerInstance();
  await sc.toggleTorch(true);
  retryCaptureFromAlert();
  toast('Flashlight turned ON 🔦 Position form and capture');
}

export function bypassQualityAlert() {
  const modal = $('modal-quality-alert');
  if (modal) modal.style.display = 'none';
  state.qualityBypassed = true;
  if (state.lastQuality && state.lastQuality.issues && state.lastQuality.issues.length > 0) {
    const pageNum = state.currentScanPage + 1;
    state.qualityWarningsBypassed.push(`Page ${pageNum}: ${state.lastQuality.issues.join(', ')}`);
  }
  if (window._proceedQualityCallback) {
    const cb = window._proceedQualityCallback;
    window._proceedQualityCallback = null;
    cb();
  }
}

export async function retakeFromRecord(recordId, targetPageIndex = null) {
  state.draftRecordId = recordId ? String(recordId).trim() : null;
  return startScan(targetPageIndex, { preserveDraftRecordId: Boolean(state.draftRecordId) });
}

export async function startScan(targetPageIndex = null, options = {}) {
  // If targetPageIndex is specified (0 for Page 1, 1 for Page 2), perform single-page retake
  if (targetPageIndex === 0 || targetPageIndex === 1) {
    return retakePage(targetPageIndex);
  }

  // Full scan reset: revoke existing object URLs to prevent memory leaks
  if (state.pageUrls) {
    if (state.pageUrls[0]) {
      try { URL.revokeObjectURL(state.pageUrls[0]); } catch (_) { }
    }
    if (state.pageUrls[1]) {
      try { URL.revokeObjectURL(state.pageUrls[1]); } catch (_) { }
    }
  }

  if (!options || !options.preserveDraftRecordId) {
    state.draftRecordId = null;
  }
  state.currentScanPage = 0;
  state.retakeTargetPage = null;
  state.pageBlobs = [null, null];
  state.pageUrls = [null, null];
  state.clientPageQualities = [null, null];
  state.qualityBypassed = false;
  state.qualityWarningsBypassed = [];

  const sc = getScannerInstance();
  if (sc) sc.resetAllPages();
  updateScanStepsUI();

  // If running inside React Native bare Android wrapper, launch native ML Kit Document Scanner
  if (isReactNativeApp()) {
    toast('Opening ML Kit Document Scanner…');
    window.ReactNativeWebView.postMessage(JSON.stringify({
      type: 'START_NATIVE_SCAN',
      maxNumDocuments: 2,
      targetPageIndex: null
    }));
    return;
  }

  go('scan');

  // Attempt real camera start
  try {
    const video = $('camera-video');
    const sheet = $('sh');
    await sc.startCamera();
    if (video) video.style.display = 'block';
    if (sheet) sheet.style.display = 'none';
    $('hnt').textContent = 'Fit the whole page inside the corners and tap the button';
  } catch (err) {
    console.warn('Camera could not be activated:', err.message);
    const video = $('camera-video');
    const sheet = $('sh');
    if (video) video.style.display = 'none';
    if (sheet) sheet.style.display = 'block';
    $('hnt').textContent = 'Camera unavailable. Tap "Upload Photo" or grant permission.';
    if (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError' || (err.message && err.message.toLowerCase().includes('permission'))) {
      openCameraPermissionModal(true);
    }
  }
}

export async function retakePage(pageIndex) {
  const targetPage = Number(pageIndex);
  if (targetPage !== 0 && targetPage !== 1) {
    console.warn('Invalid target page index for retake:', pageIndex);
    return;
  }

  // Set currentScanPage and retakeTargetPage
  state.currentScanPage = targetPage;
  state.retakeTargetPage = targetPage;
  state.qualityBypassed = false;

  // If running inside React Native bare Android wrapper, launch native ML Kit Document Scanner for target page
  if (isReactNativeApp()) {
    const pageName = targetPage === 0 ? 'Page 1 (Vitals & Details)' : 'Page 2 (Clinical Exam & Referral)';
    toast(`Opening scanner for ${pageName}…`);
    window.ReactNativeWebView.postMessage(JSON.stringify({
      type: 'START_NATIVE_SCAN',
      maxNumDocuments: 1,
      targetPageIndex: targetPage
    }));
    return;
  }

  // Web-only fallback: clear target page and navigate to web scan screen
  if (state.pageUrls && state.pageUrls[targetPage]) {
    try {
      URL.revokeObjectURL(state.pageUrls[targetPage]);
    } catch (_) { }
    state.pageUrls[targetPage] = null;
  }
  state.pageBlobs[targetPage] = null;
  if (state.clientPageQualities) {
    state.clientPageQualities[targetPage] = null;
  }

  const sc = getScannerInstance();
  if (sc) {
    sc.removePage(targetPage);
    sc.currentPage = targetPage;
  }

  updateScanStepsUI();
  go('scan');

  // Start camera feed
  try {
    const video = $('camera-video');
    const sheet = $('sh');
    await sc.startCamera();
    if (video) video.style.display = 'block';
    if (sheet) sheet.style.display = 'none';
    const pageName = targetPage === 0 ? 'Page 1 (Vitals & Details)' : 'Page 2 (Clinical Exam & Referral)';
    $('hnt').textContent = `Retaking ${pageName}. Other page is preserved.`;
    toast(`Retaking ${pageName}. Other page preserved.`);
  } catch (err) {
    console.warn('Camera could not be activated on retake:', err.message);
    const video = $('camera-video');
    const sheet = $('sh');
    if (video) video.style.display = 'none';
    if (sheet) sheet.style.display = 'block';
    $('hnt').textContent = 'Camera unavailable. Tap "Upload Photo" or grant permission.';
    if (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError' || (err.message && err.message.toLowerCase().includes('permission'))) {
      openCameraPermissionModal(true);
    }
  }
}

export async function backToScan() {
  if (isReactNativeApp()) {
    go('home');
    return;
  }

  const sc = getScannerInstance();
  // Preserve all existing page data; set active page to the last captured page or page 0
  state.currentScanPage = state.pageBlobs[1] ? 1 : 0;
  if (sc) {
    sc.currentPage = state.currentScanPage;
    sc.onThumbnailsUpdated(sc.pages);
  }
  updateScanStepsUI();
  go('scan');

  try {
    const video = $('camera-video');
    const sheet = $('sh');
    await sc.startCamera();
    if (video) video.style.display = 'block';
    if (sheet) sheet.style.display = 'none';
    $('hnt').textContent = 'Fit page inside corners, or tap a thumbnail below to retake.';
  } catch (err) {
    console.warn('Camera could not be activated on backToScan:', err.message);
  }
}

export function closeScan() {
  state.retakeTargetPage = null;
  const sc = getScannerInstance();
  sc.stopCamera();
  const video = $('camera-video');
  if (video) video.style.display = 'none';
  go('home');
}

export function takePhotoWithCamera() {
  if (isReactNativeApp()) {
    const isRetake = (state.retakeTargetPage === 0 || state.retakeTargetPage === 1);
    const targetIdx = isRetake ? state.retakeTargetPage : (state.pageBlobs && state.pageBlobs[0] ? 1 : 0);
    toast(`Opening scanner for Page ${targetIdx + 1}…`);
    window.ReactNativeWebView.postMessage(JSON.stringify({
      type: 'START_NATIVE_SCAN',
      maxNumDocuments: 1,
      targetPageIndex: targetIdx
    }));
    return;
  }

  const input = $('camera-photo-input');
  if (input) {
    input.value = '';
    input.click();
  }
}

export function uploadFromGallery() {
  const input = $('camera-gallery-input');
  if (input) {
    input.value = '';
    input.click();
  }
}

export function uploadPhoto() {
  uploadFromGallery();
}

export async function flipCamera() {
  const sc = getScannerInstance();
  try {
    const nextMode = sc.facingMode === 'environment' ? 'front' : 'back';
    toast(`Switching to ${nextMode} camera…`);
    await sc.switchCamera();
    const video = $('camera-video');
    const sheet = $('sh');
    if (video) video.style.display = 'block';
    if (sheet) sheet.style.display = 'none';
  } catch (err) {
    console.warn('Switch camera error:', err);
    toast(`Camera flip: ${err.message || 'unavailable on this device'}`, true);
  }
}

export async function captureCurrentPage() {
  if (isReactNativeApp()) {
    const isRetake = (state.retakeTargetPage === 0 || state.retakeTargetPage === 1);
    const targetIdx = isRetake ? state.retakeTargetPage : state.currentScanPage;
    toast(`Opening scanner for Page ${targetIdx + 1}…`);
    window.ReactNativeWebView.postMessage(JSON.stringify({
      type: 'START_NATIVE_SCAN',
      maxNumDocuments: 1,
      targetPageIndex: targetIdx
    }));
    return;
  }

  const sc = getScannerInstance();
  const flash = $('fl');
  if (flash) {
    flash.classList.remove('f');
    void flash.offsetWidth;
    flash.classList.add('f');
  }

  let captured = null;
  if (sc.isCameraActive) {
    try {
      captured = await sc.captureCurrentFrame();
    } catch (err) {
      console.warn('Frame capture failed:', err);
    }
  }

  // If no webcam frame, handle demo vs real camera path
  if (!captured) {
    if (isDemoSheetAllowed()) {
      try {
        captured = await generatePageCanvasBlob(state.currentScanPage + 1);
        if (captured) {
          sc.setPageImage(state.currentScanPage, captured.blob, captured.url, `page_${state.currentScanPage + 1}.jpg`);
        }
      } catch (err) {
        console.warn('Synthetic generation failed:', err);
      }
    } else {
      // Production path: camera inactive -> open take photo camera picker and show toast
      takePhotoWithCamera();
      toast('📷 Please select or capture an image using your device camera.');
      return;
    }
  }

  // SIMPLIFIED: No quality checks - proceed immediately
  const applyCapture = () => {
    state.pageBlobs[state.currentScanPage] = captured.blob;
    state.pageUrls[state.currentScanPage] = captured.url;
    if (!state.clientPageQualities) state.clientPageQualities = [null, null];
    state.clientPageQualities[state.currentScanPage] = captured.quality || null;

    // Check if BOTH pages are now present (either normal 2-page flow completed, OR a retaken page completed the pair)
    if (state.pageBlobs[0] && state.pageBlobs[1]) {
      sc.stopCamera();
      const video = $('camera-video');
      if (video) video.style.display = 'none';
      toast(`✅ Page ${state.currentScanPage + 1} captured! Both pages ready.`);
      proceedToPairsScreen();
    } else if (state.currentScanPage === 0) {
      // Page 1 captured, Page 2 still needed
      state.currentScanPage = 1;
      sc.currentPage = 1;
      state.qualityBypassed = false;
      updateScanStepsUI();
      toast('✅ Page 1 captured! Now scan Page 2 (Back side)');
    } else {
      // Page 2 captured, but Page 1 still needed
      state.currentScanPage = 0;
      sc.currentPage = 0;
      state.qualityBypassed = false;
      updateScanStepsUI();
      toast('✅ Page 2 captured! Now scan Page 1 (Front side)');
    }
  };

  // SKIP quality checks - go straight to apply
  applyCapture();
}

export async function onFileUploaded(event) {
  const files = event.target?.files ? Array.from(event.target.files) : [];
  if (!files || files.length === 0) {
    console.warn('No file selected from input');
    return;
  }

  // Pre-validate all selected files BEFORE modifying any state or DOM
  const validMimes = [
    'image/jpeg', 'image/png', 'image/webp', 'image/jpg',
    'image/heic', 'image/heif', 'image/heic-sequence', 'image/heif-sequence'
  ];
  const maxSize = 20 * 1024 * 1024; // 20MB

  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    const isHeic = f.name && /\.(heic|heif)$/i.test(f.name);
    if (!validMimes.includes(f.type) && !isHeic) {
      toast(`❌ "${f.name || 'File'}" is not a valid image. Please select JPEG, PNG, WebP, or HEIC.`, true);
      if (event.target) event.target.value = '';
      return;
    }
    if (f.size > maxSize) {
      toast(`❌ "${f.name || 'File'}" exceeds the 20 MB limit.`, true);
      if (event.target) event.target.value = '';
      return;
    }
  }

  const sc = getScannerInstance();
  const processing = $('processing');
  if (processing) processing.style.display = 'block';

  try {
    const isRetakeMode = (state.retakeTargetPage === 0 || state.retakeTargetPage === 1) ||
      (state.currentScanPage === 0 && Boolean(state.pageBlobs[1]));
    const targetRetakePage = (state.retakeTargetPage === 0 || state.retakeTargetPage === 1)
      ? state.retakeTargetPage
      : state.currentScanPage;

    if (isRetakeMode) {
      // Retake Mode (BUG-04 compatibility):
      // Only replace the targeted page. Untouched page MUST remain preserved.
      const pageIdx = targetRetakePage;
      const fileToUpload = files[0];

      if (state.pageUrls && state.pageUrls[pageIdx]) {
        try { URL.revokeObjectURL(state.pageUrls[pageIdx]); } catch (_) { }
      }

      const res = await sc.handleFileUpload(fileToUpload, pageIdx);
      state.pageBlobs[pageIdx] = res.blob;
      state.pageUrls[pageIdx] = res.url;
      if (!state.clientPageQualities) state.clientPageQualities = [null, null];
      state.clientPageQualities[pageIdx] = res.quality || null;
      state.retakeTargetPage = null;

      if (processing) processing.style.display = 'none';

      if (files.length > 1) {
        toast(`✅ Retake: Page ${pageIdx + 1} updated using first image. Untouched page preserved.`);
      } else {
        toast(`✅ Page ${pageIdx + 1} updated! Both pages ready.`);
      }

      if (state.pageBlobs[0] && state.pageBlobs[1]) {
        sc.stopCamera();
        const video = $('camera-video');
        if (video) video.style.display = 'none';
        proceedToPairsScreen();
      }
    } else if (files.length >= 2) {
      // Dual Upload Mode:
      // files[0] -> Page 1 (slot 0), files[1] -> Page 2 (slot 1)
      if (files.length > 2) {
        toast(`Selected ${files.length} images: using first 2 as Page 1 and Page 2.`);
      }

      // Revoke any existing object URLs before setting new ones
      if (state.pageUrls) {
        if (state.pageUrls[0]) { try { URL.revokeObjectURL(state.pageUrls[0]); } catch (_) { } }
        if (state.pageUrls[1]) { try { URL.revokeObjectURL(state.pageUrls[1]); } catch (_) { } }
      }

      const res1 = await sc.handleFileUpload(files[0], 0);
      const res2 = await sc.handleFileUpload(files[1], 1);

      state.pageBlobs[0] = res1.blob;
      state.pageUrls[0] = res1.url;
      state.pageBlobs[1] = res2.blob;
      state.pageUrls[1] = res2.url;
      if (!state.clientPageQualities) state.clientPageQualities = [null, null];
      state.clientPageQualities = [res1.quality || null, res2.quality || null];
      state.retakeTargetPage = null;

      sc.stopCamera();
      const video = $('camera-video');
      if (video) video.style.display = 'none';
      if (processing) processing.style.display = 'none';
      toast('✅ Both Page 1 and Page 2 uploaded! Opening preview.');
      proceedToPairsScreen();
    } else {
      // Single Upload Mode (Fresh scan):
      const fileToUpload = files[0];
      const pageIdx = state.currentScanPage;

      if (state.pageUrls && state.pageUrls[pageIdx]) {
        try { URL.revokeObjectURL(state.pageUrls[pageIdx]); } catch (_) { }
      }

      const res = await sc.handleFileUpload(fileToUpload, pageIdx);
      state.pageBlobs[pageIdx] = res.blob;
      state.pageUrls[pageIdx] = res.url;
      if (!state.clientPageQualities) state.clientPageQualities = [null, null];
      state.clientPageQualities[pageIdx] = res.quality || null;

      if (state.pageBlobs[0] && state.pageBlobs[1]) {
        sc.stopCamera();
        const video = $('camera-video');
        if (video) video.style.display = 'none';
        if (processing) processing.style.display = 'none';
        toast(`✅ Page ${pageIdx + 1} uploaded! Both pages ready.`);
        proceedToPairsScreen();
      } else if (pageIdx === 0) {
        state.currentScanPage = 1;
        sc.currentPage = 1;
        state.qualityBypassed = false;
        updateScanStepsUI();
        if (processing) processing.style.display = 'none';
        toast('✅ Page 1 uploaded! Now select Page 2 photo.');
      } else {
        state.currentScanPage = 0;
        sc.currentPage = 0;
        state.qualityBypassed = false;
        updateScanStepsUI();
        if (processing) processing.style.display = 'none';
        toast('✅ Page 2 uploaded! Now select Page 1 photo.');
      }
    }
  } catch (err) {
    console.error('❌ File upload error:', err);
    if (processing) processing.style.display = 'none';
    toast('❌ ' + (err.message || 'Failed to process photo'), true);
  } finally {
    // Reset file input
    const input = event.target;
    if (input) input.value = '';
  }
}

export async function loadDemoSamples() {
  if (!isDemoMode()) {
    toast('Demo sheet generator is disabled outside DEMO_MODE');
    return;
  }
  const sc = getScannerInstance();
  toast('Synthesizing 2-page clinic intake form…');
  try {
    await sc.loadSyntheticSample('filled');
    state.pageBlobs[0] = sc.pages[0].blob;
    state.pageUrls[0] = sc.pages[0].url;
    state.pageBlobs[1] = sc.pages[1].blob;
    state.pageUrls[1] = sc.pages[1].url;
    sc.stopCamera();
    proceedToPairsScreen();
  } catch (err) {
    toast('Failed to load demo sample: ' + err.message, true);
  }
}

function updateScanStepsUI() {
  const p = state.currentScanPage;
  const s1 = $('s1');
  const s2 = $('s2');
  const s3 = $('s3');
  const stl = $('stl');
  const sh = $('sh');

  if (s1) s1.className = p >= 0 ? 'on' : '';
  if (s2) s2.className = p >= 1 ? 'on' : '';
  if (s3) s3.className = '';

  if (stl) {
    stl.textContent = p === 0
      ? 'Scan Page 1: Vitals & Details'
      : 'Scan Page 2: Clinical Exam & Referral';
  }
  if (sh) {
    sh.dataset.t = `Health intake form · Page ${p + 1}`;
  }
}

export function swapScanPages() {
  const tmpBlob = state.pageBlobs[0];
  state.pageBlobs[0] = state.pageBlobs[1];
  state.pageBlobs[1] = tmpBlob;

  const tmpUrl = state.pageUrls[0];
  state.pageUrls[0] = state.pageUrls[1];
  state.pageUrls[1] = tmpUrl;

  if (state.clientPageQualities) {
    const tmpQ = state.clientPageQualities[0];
    state.clientPageQualities[0] = state.clientPageQualities[1];
    state.clientPageQualities[1] = tmpQ;
  }

  const sc = getScannerInstance();
  if (sc && sc.pages) {
    const tmpPage = sc.pages[0];
    sc.pages[0] = sc.pages[1];
    sc.pages[1] = tmpPage;
    if (typeof sc.onThumbnailsUpdated === 'function') {
      sc.onThumbnailsUpdated(sc.pages);
    }
  }

  const prev1 = $('pairs-p1-preview');
  const prev2 = $('pairs-p2-preview');
  if (prev1 && state.pageUrls[0]) prev1.style.backgroundImage = `url('${state.pageUrls[0]}')`;
  if (prev2 && state.pageUrls[1]) prev2.style.backgroundImage = `url('${state.pageUrls[1]}')`;

  const swapAlert = $('pairs-swap-alert');
  if (swapAlert) swapAlert.style.display = 'none';

  toast('Pages swapped! Slot 1 and Slot 2 exchanged. 🔀');
}

export function classifyFooterLocally(code, pageType = 'history') {
  if (!code || typeof code !== 'string' || !code.trim()) {
    return { id: null, name: 'Unspecified Form', family: null, matched: false };
  }
  const clean = code.toUpperCase().replace(/\s+/g, ' ');
  const norm = code.toLowerCase().replace(/[^a-z0-9]/g, '');

  if (norm.includes('pcs93') || clean.includes('ASF-D&A-PCS-9.3') || clean.includes('PCS-9.3') || clean.includes('PCS 9.3')) {
    return { id: 'tpl_paediatric_history_v9_3', name: 'Paediatric History v9.3', family: 'paediatric', matched: true };
  }
  if (norm.includes('pcs97') || clean.includes('ASF-D&A-PCS-9.7') || clean.includes('PCS-9.7') || clean.includes('PCS 9.7') ||
    norm.includes('pcs11') || clean.includes('ASF-D&A-PCS-11') || clean.includes('PCS-11') || clean.includes('PCS 11') || clean.includes('11.0/11/26')) {
    return { id: 'tpl_paediatric_examination_v9_7', name: 'Paediatric Exam (v9.7 / v11.0)', family: 'paediatric', matched: true };
  }
  // Adult forms explicitly marked as unsupported under paediatric-only requirement
  if (norm.includes('acs91') || clean.includes('ASF-D&A-ACS-9.1') || clean.includes('ACS-9.1') || clean.includes('ACS 9.1') ||
    norm.includes('ac91') || clean.includes('ASF-D&A-AC 9.1') || clean.includes('AC 9.1') || clean.includes('AC-9.1')) {
    return { id: null, name: 'Unsupported Adult Form', family: 'unsupported_adult', matched: false, unsupported: true };
  }
  return { id: null, name: 'Unknown Form', family: null, matched: false };
}

export function showUnsupportedModal() {
  const modal = $('unsupported-form-modal');
  if (modal) modal.classList.add('on');
}

export function dismissUnsupportedModal(retake = false) {
  const modal = $('unsupported-form-modal');
  if (modal) modal.classList.remove('on');
  if (retake) {
    const sc = getScannerInstance();
    if (sc) sc.resetAllPages();
    startScan();
    toast('Scan cancelled. Please retake photo with clear document footers.');
    return;
  }
  state.detectedTemplateIds = ['tpl_paediatric_history_v9_3', 'tpl_paediatric_examination_v9_7'];
  state.formFamily = 'paediatric';
  const t1Badge = $('pairs-t1-badge');
  const t2Badge = $('pairs-t2-badge');
  if (t1Badge) {
    t1Badge.textContent = 'Paediatric History v9.3';
    t1Badge.style.display = 'block';
  }
  if (t2Badge) {
    t2Badge.textContent = 'Paediatric Exam v9.7';
    t2Badge.style.display = 'block';
  }
  const familyWarn = $('pairs-family-warning');
  if (familyWarn) familyWarn.style.display = 'none';
  toast('Selected template: Paediatric School Health Screening (v9.3 / v9.7)');
}

function _hydrateCampsFromCache() {
  if (Array.isArray(state.camps) && state.camps.length > 0) return state.camps;
  try {
    const key = 'i2i_dash_cache_' + (localStorage.getItem('clinic_community_id') || 'default');
    const raw = localStorage.getItem(key);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (parsed && Array.isArray(parsed.camps) && parsed.camps.length > 0 && (Date.now() - (parsed.ts || 0) < 86400000)) {
      state.camps = parsed.camps;
      if (!state.selectedCampId && state.camps[0]) {
        state.selectedCampId = state.camps[0].id;
      }
      return state.camps;
    }
  } catch (_) { }
  return [];
}

function _populatePairsCampInputs(campsList, preserveUserTyped = false) {
  const list = Array.isArray(campsList) ? campsList : [];
  const selectedCamp = list.find(c => c.id === state.selectedCampId) || list[0] || null;
  if (selectedCamp && !state.selectedCampId) {
    state.selectedCampId = selectedCamp.id;
  }
  const campSelect = $('pairs-camp-select');
  const campDatalist = $('pairs-camp-datalist');
  const campInput = $('pairs-camp-input');
  const defaultCampName = selectedCamp ? selectedCamp.name : '';

  if (campDatalist) {
    campDatalist.innerHTML = list.map(c =>
      `<option value="${escapeHtml(c.name)}">${escapeHtml(c.name)}</option>`
    ).join('');
  }
  if (campSelect) {
    campSelect.innerHTML = list.map(c =>
      `<option value="${c.id}" ${c.id === state.selectedCampId ? 'selected' : ''}>${escapeHtml(c.name)}</option>`
    ).join('');
  }
  if (campInput && (!preserveUserTyped || !campInput.value.trim())) {
    campInput.value = defaultCampName || '';
  }
}

function proceedToPairsScreen() {
  state.retakeTargetPage = null;
  const runBtn = $('extract-run-btn');
  if (runBtn) {
    runBtn.disabled = false;
    runBtn.innerHTML = `<svg viewBox="0 0 24 24" style="width:18px;height:18px;"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z" /></svg> Save &amp; Transcribe Document Pages`;
  }
  const p1 = state.pageUrls[0];
  const p2 = state.pageUrls[1];

  // GET THE PREVIEW ELEMENTS FIRST
  const prev1 = $('pairs-p1-preview');
  const prev2 = $('pairs-p2-preview');
  const sc = getScannerInstance();

  if (prev1) {
    if (p1) {
      prev1.style.backgroundImage = `url('${p1}')`;
    } else {
      prev1.style.backgroundImage = 'none';
    }
    const isHeic1 = (sc?.pages?.[0]?.name || '').toLowerCase().match(/\.(heic|heif)$/);
    if (isHeic1 && !prev1.querySelector('.heic-format-indicator')) {
      const b = document.createElement('div');
      b.className = 'heic-format-indicator';
      b.style.cssText = 'position:absolute;bottom:8px;left:8px;background:rgba(0,0,0,0.7);color:#fff;font-size:11px;padding:3px 8px;border-radius:6px;pointer-events:none;';
      b.textContent = '📸 iPhone HEIC Document';
      prev1.style.position = 'relative';
      prev1.appendChild(b);
    }
  }
  if (prev2) {
    if (p2) {
      prev2.style.backgroundImage = `url('${p2}')`;
    } else {
      prev2.style.backgroundImage = 'none';
    }
    const isHeic2 = (sc?.pages?.[1]?.name || '').toLowerCase().match(/\.(heic|heif)$/);
    if (isHeic2 && !prev2.querySelector('.heic-format-indicator')) {
      const b = document.createElement('div');
      b.className = 'heic-format-indicator';
      b.style.cssText = 'position:absolute;bottom:8px;left:8px;background:rgba(0,0,0,0.7);color:#fff;font-size:11px;padding:3px 8px;border-radius:6px;pointer-events:none;';
      b.textContent = '📸 iPhone HEIC Document';
      prev2.style.position = 'relative';
      prev2.appendChild(b);
    }
  }

  // Update button texts for Slot 1 and Slot 2
  const retake1Btn = $('pairs-retake-p1-btn');
  const retake2Btn = $('pairs-retake-p2-btn');
  const btnRetakeP1 = $('btn-retake-p1');
  const btnRetakeP2 = $('btn-retake-p2');

  if (retake1Btn) retake1Btn.textContent = p1 ? '🔄 Retake Page 1' : '📸 Scan Page 1';
  if (retake2Btn) retake2Btn.textContent = p2 ? '🔄 Retake Page 2' : '📸 Scan Page 2';
  if (btnRetakeP1) btnRetakeP1.textContent = p1 ? '🔄 Retake' : '📸 Scan';
  if (btnRetakeP2) btnRetakeP2.textContent = p2 ? '🔄 Retake' : '📸 Scan';

  // Page 1 vs Page 2 Slot Swap Heuristic
  const n0 = ((sc && sc.pages && sc.pages[0] && sc.pages[0].name) || '').toLowerCase();
  const n1 = ((sc && sc.pages && sc.pages[1] && sc.pages[1].name) || '').toLowerCase();
  const p2Keywords = ['page2', 'page_2', 'p2', 'health', 'assessment', 'exam', 'system'];
  const p1Keywords = ['page1', 'page_1', 'p1', 'student', 'admission', 'personal'];
  const p0IsP2 = p2Keywords.some(k => n0.includes(k));
  const p1IsP1 = p1Keywords.some(k => n1.includes(k));
  const swapAlert = $('pairs-swap-alert');
  if (swapAlert) {
    swapAlert.style.display = (p0IsP2 && p1IsP1) ? 'block' : 'none';
  }

  // Template Classification & Badges (Task 5 Phase 2)
  const t1Badge = $('pairs-t1-badge');
  const t2Badge = $('pairs-t2-badge');
  const familyWarn = $('pairs-family-warning');
  const familyWarnMsg = $('pairs-family-warning-msg');

  const p0Meta = (sc && sc.pages && sc.pages[0]) || {};
  const p1Meta = (sc && sc.pages && sc.pages[1]) || {};
  const f0Code = p0Meta.footer_code || p0Meta.footerCode || '';
  const f1Code = p1Meta.footer_code || p1Meta.footerCode || '';

  const t1 = classifyFooterLocally(f0Code, 'history');
  const t2 = classifyFooterLocally(f1Code, 'examination');

  const campsList = Array.isArray(state.camps) ? state.camps : [];
  const selectedCamp = campsList.find(c => c.id === state.selectedCampId);
  const campTarget = (selectedCamp && selectedCamp.target_group) || (state.currentCamp && state.currentCamp.target_group) || null;

  if (!p1 || !p2) {
    // Waiting for companion page to be captured
    state.detectedTemplateIds = null;
    state.formFamily = null;
    if (t1Badge) {
      t1Badge.textContent = t1.matched ? t1.name : (p1 ? 'Paediatric History (Page 1 Ready)' : '');
      t1Badge.style.display = p1 ? 'block' : 'none';
    }
    if (t2Badge) {
      t2Badge.textContent = t2.matched ? t2.name : (p2 ? 'Paediatric Exam (Page 2 Ready)' : '');
      t2Badge.style.display = p2 ? 'block' : 'none';
    }
    if (familyWarn) familyWarn.style.display = 'none';
  } else if (t1.unsupported || t2.unsupported) {
    // Explicitly unsupported adult form detected
    state.detectedTemplateIds = null;
    state.formFamily = 'unsupported';
    if (t1Badge) { t1Badge.textContent = t1.name || 'Unsupported Form'; t1Badge.style.display = 'block'; }
    if (t2Badge) { t2Badge.textContent = t2.name || 'Unsupported Form'; t2Badge.style.display = 'block'; }
    if (familyWarn) {
      familyWarn.style.display = 'block';
      if (familyWarnMsg) {
        familyWarnMsg.textContent = 'Adult screening forms are not supported. Ink 2 Insight is exclusively for paediatric screening (ASF-D&A-PCS-9.3 / 9.7).';
      }
    }
    toast('Adult screening forms are no longer supported. Please scan paediatric forms.', true);
  } else if (t1.id === 'tpl_paediatric_examination_v9_7' && t2.id === 'tpl_paediatric_history_v9_3') {
    // Inverted page order: Examination in Slot 1, History in Slot 2
    state.detectedTemplateIds = ['tpl_paediatric_history_v9_3', 'tpl_paediatric_examination_v9_7'];
    state.formFamily = 'paediatric';
    if (t1Badge) { t1Badge.textContent = 'Paediatric Exam v9.7 (Slot 1)'; t1Badge.style.display = 'block'; }
    if (t2Badge) { t2Badge.textContent = 'Paediatric History v9.3 (Slot 2)'; t2Badge.style.display = 'block'; }
    if (swapAlert) swapAlert.style.display = 'block';
    if (familyWarn) {
      familyWarn.style.display = 'block';
      if (familyWarnMsg) {
        familyWarnMsg.textContent = 'Inverted pages detected: Slot 1 is Examination (v9.7) and Slot 2 is History (v9.3). Tap "Swap Page 1 & Page 2 Slots" below to align.';
      }
    }
    toast('Inverted pages detected! Tap "Swap Page 1 & Page 2 Slots" to align before extracting.', true);
  } else {
    // Standard two-page paediatric screening workflow: automatically assign Paediatric History to Page 1 and Examination to Page 2
    state.detectedTemplateIds = ['tpl_paediatric_history_v9_3', 'tpl_paediatric_examination_v9_7'];
    state.formFamily = 'paediatric';
    if (t1Badge) {
      t1Badge.textContent = t1.matched ? t1.name : 'Paediatric History v9.3';
      t1Badge.style.display = 'block';
    }
    if (t2Badge) {
      t2Badge.textContent = t2.matched ? t2.name : 'Paediatric Exam v9.7';
      t2Badge.style.display = 'block';
    }
    if (familyWarn) familyWarn.style.display = 'none';
  }

  // Populate Camp Dropdown & Datalist in Pairs (hydrate cache + lazy fetch if memory empty)
  const initialCamps = _hydrateCampsFromCache();
  _populatePairsCampInputs(initialCamps, false);
  if (initialCamps.length === 0 && typeof api.getCamps === 'function') {
    api.getCamps().then(fetched => {
      if (Array.isArray(fetched) && fetched.length > 0) {
        state.camps = fetched;
        if (!state.selectedCampId) state.selectedCampId = fetched[0].id;
        _populatePairsCampInputs(fetched, true);
      }
    }).catch(() => { });
  }

  if ($('pairs-person-name')) $('pairs-person-name').value = '';
  if ($('pairs-err')) $('pairs-err').textContent = '';

  go('pairs');
}

// Generate high quality canvas JPEG blob for demo testing
function generatePageCanvasBlob(pageNumber) {
  if (!isDemoMode()) {
    throw new Error('Synthetic demo generator is disabled outside DEMO_MODE');
  }
  return new Promise((resolve) => {
    const canvas = document.createElement('canvas');
    canvas.width = 1200;
    canvas.height = 1600;
    const ctx = canvas.getContext('2d');

    // Paper background
    ctx.fillStyle = '#FFFFFF';
    ctx.fillRect(0, 0, canvas.width, canvas.height);

    // Header styling
    ctx.fillStyle = '#0E7C6B';
    ctx.fillRect(40, 40, canvas.width - 80, 110);
    ctx.fillStyle = '#FFFFFF';
    ctx.font = 'bold 36px "Figtree", sans-serif';
    ctx.fillText(`HEALTH CAMP INTAKE FORM — PAGE ${pageNumber}`, 70, 105);

    // Form Lines
    ctx.strokeStyle = '#D5E0DD';
    ctx.lineWidth = 2;
    for (let y = 200; y < canvas.height - 100; y += 70) {
      ctx.beginPath();
      ctx.moveTo(70, y);
      ctx.lineTo(canvas.width - 70, y);
      ctx.stroke();
    }

    // Sample handwritten text simulation
    ctx.fillStyle = '#14233A';
    ctx.font = '500 30px "Bricolage Grotesque", sans-serif';
    if (pageNumber === 1) {
      ctx.fillText('Patient Name: Rahul Sharma            Age: 24   Gender: Male', 70, 255);
      ctx.fillText('Blood Pressure: 118/76 mmHg           Pulse: 74 bpm', 70, 325);
      ctx.fillText('Height: 172 cm                        Weight: 65 kg', 70, 395);
      ctx.fillText('Blood Group: O+                       DOB: 14/08/2000', 70, 465);
      ctx.fillText('Mobile: 9876543210                    Allergies: No known allergies', 70, 535);
      ctx.fillText('Previous Surgery: None                Physical Activity: Football, gym', 70, 605);
      ctx.fillText('Family History: Father has diabetes   Mother has hypertension', 70, 675);
    } else {
      ctx.fillText('Examination: Normal respiratory sounds. Dental caries noted.', 70, 255);
      ctx.fillText('General Signs: Pallor - No            Edema - No', 70, 325);
      ctx.fillText('Respiratory System: Normal            CVS: Normal S1 S2', 70, 395);
      ctx.fillText('Vision: Right 6/6                     Left 6/6 (Unaided)', 70, 465);
      ctx.fillText('Dental Advice: Dental OPD referral for molar restoration', 70, 535);
      ctx.fillText('Physician Sign: Dr. Priya, MD         Status: Fit with dental follow-up', 70, 605);
    }

    canvas.toBlob(blob => {
      const url = URL.createObjectURL(blob);
      resolve({ blob, url });
    }, 'image/jpeg', 0.9);
  });
}

// ==========================================================================
// 5. Vision AI Extraction & Save
// ==========================================================================

export async function saveAndExtract() {
  // Guard: Don't attempt extraction without authentication
  const authToken = localStorage.getItem('auth_token');
  if (!authToken) {
    console.warn('[saveAndExtract] No auth token found, redirecting to login');
    toast('Please sign in to scan documents', false);
    go('login');
    return;
  }

  const p1 = state.pageBlobs[0];
  const p2 = state.pageBlobs[1];
  const campInput = $('pairs-camp-input');
  const campSelect = $('pairs-camp-select');
  const rawCamp = ((campInput && campInput.value) || (campSelect && campSelect.value) || '').trim();
  const nameInput = $('pairs-person-name')?.value.trim() || '';
  const err = $('pairs-err');
  const runBtn = $('extract-run-btn');

  let campsList = _hydrateCampsFromCache();
  let campsFetchErr = null;
  if (campsList.length === 0 && typeof api.getCamps === 'function') {
    const fetchedCamps = await api.getCamps().catch((e) => { campsFetchErr = e; return []; });
    if (Array.isArray(fetchedCamps) && fetchedCamps.length > 0) {
      campsList = fetchedCamps;
      state.camps = fetchedCamps;
      if (!state.selectedCampId) state.selectedCampId = fetchedCamps[0].id;
      _populatePairsCampInputs(fetchedCamps, true);
    }
  }
  if (campsList.length === 0) {
    if (campsFetchErr && campsFetchErr.status === 403 && campsFetchErr.data?.code === 'MISSING_TENANT_IDENTITY') {
      const noTenantMsg = 'Account has no active clinic or camp membership yet. Please join with a Camp Code or ask your Admin.';
      toast(noTenantMsg, true);
      if (err) err.textContent = noTenantMsg;
      return;
    }
    if (state.userRole === 'worker') {
      const noCampMsg = 'No active camp is assigned to this worker login. Please sign out and sign in once using your Camp Join Code (CAMP-XXXXXX).';
      toast(noCampMsg, true);
      if (err) err.textContent = noCampMsg;
      return;
    }
  }
  let campId = null;

  // 1. Try to match typed organization name against existing camps by ID or Name
  if (rawCamp) {
    const matched = campsList.find(c =>
      c.id === rawCamp ||
      (c.name && c.name.trim().toLowerCase() === rawCamp.toLowerCase())
    );
    if (matched) {
      campId = matched.id;
      state.selectedCampId = matched.id;
    }
  }

  // 2. If user typed a new custom organization/camp name, auto-create it on the fly
  if (!campId && rawCamp) {
    try {
      const todayStr = new Date().toISOString().slice(0, 10);
      const newCamp = await api.createCamp(rawCamp, 100, todayStr);
      if (newCamp && newCamp.id) {
        campId = newCamp.id;
        state.selectedCampId = newCamp.id;
        state.camps = [newCamp, ...campsList];
      }
    } catch (createErr) {
      console.warn('Failed to auto-create camp, falling back:', createErr);
    }
  }

  // 3. Fallback to existing selected camp or first available camp
  if (!campId) {
    campId = state.selectedCampId || (campsList[0] ? campsList[0].id : null);
  }

  // 4. Default fallback if absolutely no camp exists yet
  if (!campId) {
    try {
      const defaultName = rawCamp || 'General Health Screening Camp';
      const todayStr = new Date().toISOString().slice(0, 10);
      const newCamp = await api.createCamp(defaultName, 100, todayStr);
      if (newCamp && newCamp.id) {
        campId = newCamp.id;
        state.selectedCampId = newCamp.id;
        state.camps = [newCamp, ...campsList];
      }
    } catch (fallbackErr) {
      console.warn('Default camp creation error:', fallbackErr);
      campId = 'camp_default';
    }
  }

  if (!p1 || !p2) {
    if (err) err.textContent = 'Both Page 1 and Page 2 must be captured.';
    return;
  }
  if (err) err.textContent = '';

  if (runBtn) {
    runBtn.disabled = true;
    runBtn.innerHTML = `
      <svg class="spin" viewBox="0 0 24 24" style="width:18px;height:18px;animation:spin 1s linear infinite;"><circle cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3" fill="none" stroke-dasharray="30 60"/></svg>
      Vision AI Transcribing Both Pages…
    `;
  }

  if (state.formFamily === 'unsupported') {
    toast('Adult screening forms are no longer supported. Please scan approved paediatric forms (ASF-D&A-PCS-9.3 / 9.7).', true);
    if (runBtn) {
      runBtn.disabled = false;
      runBtn.innerHTML = `Extract & Transcribe Both Pages`;
    }
    return;
  }

  if (!state.detectedTemplateIds || state.detectedTemplateIds.length < 2) {
    state.detectedTemplateIds = ['tpl_paediatric_history_v9_3', 'tpl_paediatric_examination_v9_7'];
    state.formFamily = 'paediatric';
  }

  const tUserClick = performance.now();
  const requestId = 'req_' + Date.now() + '_' + Math.random().toString(36).substring(2, 8);

  if (!state.draftRecordId) {
    state.draftRecordId = _generateUuidV4();
  }
  state.isExtracting = true;
  const extOverlay = $('extraction-loading-overlay');
  const setExtStage = (pct, title, detail) => {
    if ($('ext-progress-bar')) $('ext-progress-bar').style.width = `${pct}%`;
    if ($('ext-stage-title')) $('ext-stage-title').textContent = title;
    if ($('ext-stage-detail')) $('ext-stage-detail').textContent = detail;
  };
  if (extOverlay) {
    setExtStage(15, 'Optimizing Pages…', 'Compressing Page 1 & Page 2 for upload');
    extOverlay.style.display = 'flex';
  }
  const _extT0 = performance.now();
  const _extTimer = setInterval(() => {
    const el = $('ext-elapsed');
    if (el) el.textContent = `${((performance.now() - _extT0) / 1000).toFixed(1)}s elapsed`;
  }, 200);
  try {
    const templateIds = state.detectedTemplateIds;
    // Recover already-paid extraction if saveRecord failed earlier on this draft (₹0.00 AI cost)
    let recordPayload = loadPendingExtract(state.draftRecordId);
    let extractRes = null;
    let clientUploadDurationMs = 0;

    if (recordPayload) {
      if (campId && campId !== 'camp_default' && recordPayload.camp_id !== campId) {
        recordPayload.camp_id = campId;
        savePendingExtract(state.draftRecordId, recordPayload);
      }
      setExtStage(75, 'Recovering Scan…', 'Saving already-transcribed record without re-calling AI');
    } else {
      // Pre-AI duplicate check if name was manually entered before calling Claude
      if (nameInput) {
        try {
          const preDup = await api.checkDuplicate(campId, nameInput, '');
          if (preDup && (preDup.is_duplicate || preDup.has_duplicate) && preDup.existing_record && preDup.existing_record.id) {
            if (extOverlay) extOverlay.style.display = 'none';
            const openExisting = confirm(
              `⚠️ Duplicate Scan Detected\n\n"${nameInput}" already exists in this camp.\n\nClick OK to open the existing record (prevents duplicate & saves AI cost), or Cancel to scan anyway.`
            );
            if (openExisting) {
              state.draftRecordId = null;
              toast(`Opened existing record for ${nameInput}`);
              await openReview(preDup.existing_record.id);
              return;
            }
            if (extOverlay) extOverlay.style.display = 'flex';
          }
        } catch (preDupErr) {
          console.warn('Pre-AI duplicate check skipped:', preDupErr);
        }
      }

      // Compress straight to backend target resolution (1400px Q80) so Render skips resize/re-encode CPU
      state.qualityBypassed = true;
      const [uploadP1, uploadP2] = await Promise.all([
        compressImageBlob(p1, 1400, 0.80).catch(() => p1),
        compressImageBlob(p2, 1400, 0.80).catch(() => p2)
      ]);
      setExtStage(45, 'Vision AI Transcribing…', 'Uploading & reading clinical fields from both pages');
      const tUploadStart = performance.now();
      extractRes = await api.extractPages(uploadP1, uploadP2, campId, true, templateIds, requestId, state.draftRecordId);
      const tUploadEnd = performance.now();
      clientUploadDurationMs = Math.round((tUploadEnd - tUploadStart) * 10) / 10;

      // Debug line comparing client and server blur scores for the same photo
      const clientBlurP1 = (state.clientPageQualities && state.clientPageQualities[0]) ? state.clientPageQualities[0].blur_score : 'N/A';
      const clientBlurP2 = (state.clientPageQualities && state.clientPageQualities[1]) ? state.clientPageQualities[1].blur_score : 'N/A';
      const serverBlurP1 = (extractRes && extractRes.quality && extractRes.quality.page1) ? extractRes.quality.page1.blur_score : 'N/A';
      const serverBlurP2 = (extractRes && extractRes.quality && extractRes.quality.page2) ? extractRes.quality.page2.blur_score : 'N/A';
      console.log(`[QualityParity] Blur Scores — Client P1: ${clientBlurP1} | Server P1: ${serverBlurP1}  ──  Client P2: ${clientBlurP2} | Server P2: ${serverBlurP2}`);

      // Show on screen behind ?debug=1
      updateQualityDebugOnScreen(clientBlurP1, serverBlurP1, clientBlurP2, serverBlurP2);

      // ── Offline Queue sentinel: scan was encrypted + queued ──────────────
      if (extractRes && extractRes._offline_queued) {
        toast(extractRes.message || '📵 Scan saved to offline queue.');
        state.offlineQueueLength = extractRes.queue_length || (state.offlineQueueLength + 1);
        _updateOfflineBadge(state.offlineQueueLength);
        if (scanner) scanner.resetAllPages();
        state.pageBlobs = [null, null];
        state.pageUrls = [null, null];
        state.draftRecordId = null;
        if (runBtn) {
          runBtn.disabled = false;
          runBtn.innerHTML = `✅ Saved Offline — Scan Next Patient`;
        }
        return;
      }

      recordPayload = buildRecordPayloadFromExtract(extractRes, campId, state.draftRecordId, nameInput, templateIds);
      savePendingExtract(state.draftRecordId, recordPayload);
    }

    const personName = recordPayload.person_name || 'Patient';
    const extPhone = recordPayload.mobile_number || '';

    // Check for duplicate patient in this camp BEFORE saving a new record
    if (!nameInput) {
      try {
        const dupRes = await api.checkDuplicate(campId, personName, extPhone);
        if (dupRes && (dupRes.is_duplicate || dupRes.has_duplicate) && dupRes.existing_record && dupRes.existing_record.id) {
          if (extOverlay) extOverlay.style.display = 'none';
          const openExisting = confirm(
            `⚠️ Duplicate Scan Detected\n\n"${personName}" already exists in this camp.\n\nClick OK to open the existing record (recommended, prevents duplicate), or Cancel to save as a new scan anyway.`
          );
          if (openExisting) {
            clearPendingExtract(state.draftRecordId);
            state.draftRecordId = null;
            toast(`Opened existing record for ${personName}`);
            await openReview(dupRes.existing_record.id);
            return;
          }
          if (extOverlay) extOverlay.style.display = 'flex';
        }
      } catch (dupErr) {
        console.warn('Pre-save duplicate check skipped:', dupErr);
      }
    }

    setExtStage(80, 'Saving Record…', `Filing ${personName} to clinical database`);
    const tSaveStart = performance.now();
    const saved = await api.saveRecord(recordPayload, requestId);
    clearPendingExtract(state.draftRecordId);
    state.draftRecordId = null;
    state._qualityRetryAttempted = false;
    const tSaveEnd = performance.now();
    const clientSaveDurationMs = Math.round((tSaveEnd - tSaveStart) * 10) / 10;
    setExtStage(100, 'Opening Verification…', 'Loading extracted fields for review');

    // Automatically load into Review Screen reusing saved record (avoids redundant GET + duplicate check)
    const tRenderStart = performance.now();
    await openReview(saved.id, { prefetchedRecord: saved, skipDuplicateCheck: true });
    const tRenderEnd = performance.now();
    const clientRenderDurationMs = Math.round((tRenderEnd - tRenderStart) * 10) / 10;
    const totalUserPerceivedMs = Math.round((tRenderEnd - tUserClick) * 10) / 10;

    const st = (extractRes && extractRes.stage_timings) || {};
    console.info(
      `[LATENCY_REPORT] req_id=${requestId} total_user_perceived=${totalUserPerceivedMs}ms ` +
      `stage_1_client_upload=${clientUploadDurationMs}ms ` +
      `stage_2_backend_reception=${st.stage_2_backend_reception_ms || 0}ms ` +
      `stage_3_preprocessing=${st.stage_3_image_preprocessing_ms || 0}ms ` +
      `stage_4_claude_api=${st.stage_4_claude_api_ms || 0}ms ` +
      `stage_5_normalization=${st.stage_5_normalization_ms || 0}ms ` +
      `stage_6_sqlite_save=${saved.sqlite_persistence_ms || clientSaveDurationMs}ms ` +
      `stage_9_client_render=${clientRenderDurationMs}ms ` +
      `tokens_in=${st.tokens_in || 0} tokens_out=${st.tokens_out || 0}`
    );

  } catch (ex) {
    console.error('Extraction error:', ex);

    // Server-side quality rejection (HTTP 422 unreadable) -> single bounded auto-bypass retry
    if (ex.status === 422 && ex.data && ex.data.error === 'unreadable' && !state._qualityRetryAttempted) {
      state._qualityRetryAttempted = true;
      state.qualityBypassed = true;
      clearInterval(_extTimer);
      await saveAndExtract();
      return;
    }

    const recovered = Boolean(state.draftRecordId && loadPendingExtract(state.draftRecordId));
    const errCode = (ex.data && ex.data.code) || '';
    const errDetail = (ex.data && ex.data.message) || ex.message || (ex.data && ex.data.error) || '';
    const errMsg = recovered
      ? `AI scan succeeded and was saved locally, but database filing hit an error${errDetail ? ` (${errDetail})` : ''}. Tap Save again to file without re-scanning.`
      : ((errCode === 'EXTRACTION_OUTCOME_UNCERTAIN' || errCode === 'EXTRACTION_PENDING_RECONCILIATION')
        ? 'AI extraction outcome is uncertain or pending reconciliation. Please do not rescan blindly; ask an administrator to resolve it.'
        : (errDetail || 'AI extraction failed. Please check network connection and retry.'));
    toast(recovered ? errMsg : `Extraction failed: ${errMsg}`, true);
    if (err) err.textContent = recovered ? errMsg : `Extraction failed: ${errMsg}`;
  } finally {
    clearInterval(_extTimer);
    state.isExtracting = false;
    const extOverlay = $('extraction-loading-overlay');
    if (extOverlay) extOverlay.style.display = 'none';
    if (runBtn) {
      runBtn.disabled = false;
      runBtn.innerHTML = `
        <svg viewBox="0 0 24 24" style="width:18px;height:18px;"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg>
        Save & Transcribe Document Pages
      `;
    }
  }
}

// ==========================================================================
// 6. Clinical Review & Verification Workflow
// ==========================================================================

export async function openReview(recordId, options = {}) {
  try {
    const { prefetchedRecord = null, skipDuplicateCheck = false } = (options && typeof options === 'object') ? options : {};
    const record = (prefetchedRecord && prefetchedRecord.id === recordId)
      ? prefetchedRecord
      : await api.getRecord(recordId);
    state.activeRecord = record;
    state.reviewDirty = false;
    const revScreen = $('review');
    if (revScreen && !revScreen._dirtyBound) {
      const markDirty = () => { if (state.currentScreen === 'review') state.reviewDirty = true; };
      revScreen.addEventListener('input', markDirty);
      revScreen.addEventListener('change', markDirty);
      revScreen._dirtyBound = true;
    }

    // Header & Titles
    if ($('review-patient-heading')) $('review-patient-heading').textContent = record.person_name || 'Patient';
    if ($('review-camp-label')) $('review-camp-label').textContent = `${record.camp_name || 'Camp'} · ${formatRelativeTime(record.created_at)}`;

    const tag = $('review-status-tag');
    if (tag) {
      const isApproved = record.status === 'reviewed' || record.status === 'approved';
      tag.textContent = isApproved ? 'Approved' : 'To check';
      tag.className = isApproved ? 'tag' : 'tag w';
    }

    // Source Document Images (Rule 10.3: Authenticated Blob URLs)
    const p1Img = $('review-p1-img');
    const p2Img = $('review-p2-img');
    if (p1Img && record.page1_preview) {
      getFileBlobUrl(record.page1_preview).then(src => { if (p1Img) p1Img.src = src; });
    } else if (p1Img) {
      p1Img.src = '';
    }
    if (p2Img && record.page2_preview) {
      getFileBlobUrl(record.page2_preview).then(src => { if (p2Img) p2Img.src = src; });
    } else if (p2Img) {
      p2Img.src = '';
    }

    // Optical Quality Bypassed Telemetry
    const qualAlert = $('review-quality-bypassed-alert');
    const qualMsg = $('review-quality-bypassed-msg');
    const bypassed = record.quality_warning_bypassed || [];
    if (qualAlert) {
      if (Array.isArray(bypassed) && bypassed.length > 0) {
        qualAlert.style.display = 'flex';
        if (qualMsg) qualMsg.textContent = `Pre-flight optical warning was bypassed during intake (${bypassed.join(' · ')}). Verify all transcribed vitals against source document.`;
      } else {
        qualAlert.style.display = 'none';
      }
    }

    const lockAlert = $('review-lock-alert');
    const lockMsg = $('review-lock-msg');
    if (lockAlert) lockAlert.style.display = 'none';

    // Phase 5: Dynamic review screen integration gated by USE_TEMPLATE_UI=1
    if (window.USE_TEMPLATE_UI === 1 && record.template_id) {
      await renderDynamicTemplateReview(record);
    } else {
      renderStaticReview(record);
    }

    // Navigate immediately, then acquire concurrency lock (+ duplicate check if not just checked) non-blockingly
    go('review');

    api.lockRecord(recordId, state.doctorName || 'Camp Admin').then(lockRes => {
      if (state.activeRecord?.id !== recordId) return;
      if (lockRes && lockRes.locked && lockRes.locked_by && lockRes.locked_by !== (state.doctorName || 'Camp Admin')) {
        if (lockAlert) lockAlert.style.display = 'flex';
        if (lockMsg) lockMsg.textContent = `🔒 Concurrency Notice: Record is locked for review by ${lockRes.locked_by}. Concurrent edits may be overwritten.`;
      } else if (lockAlert) {
        lockAlert.style.display = 'none';
      }
    }).catch(e => {
      console.warn('Could not acquire record lock:', e);
    });

    if (!skipDuplicateCheck) {
      checkDuplicatePatient();
    }

  } catch (err) {
    toast('Error loading record: ' + err.message, true);
  }
}

export function switchDynamicReviewTab(tabKey) {
  const tabs = document.querySelectorAll('#dynamic-review-tabs .review-tab-btn');
  tabs.forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-tab') === tabKey);
  });
  const secs = document.querySelectorAll('#dynamic-review-content .review-section');
  secs.forEach(sec => {
    sec.classList.toggle('active', sec.getAttribute('data-tab') === tabKey);
  });
}

export async function renderDynamicTemplateReview(record) {
  const dynTabsContainer = $('dynamic-review-tabs');
  const dynContentContainer = $('dynamic-review-content');
  const staticTabs = $('static-review-tabs');
  const staticSecs = ['personal', 'vitals', 'medical', 'family', 'health', 'system', 'vision', 'referral'];

  try {
    let tpl = templateCache.get(record.template_id);
    if (!tpl) {
      tpl = await api.getTemplate(record.template_id, true);
      if (tpl) templateCache.set(record.template_id, tpl);
    }

    if (!tpl || (!tpl.tabs && !tpl.sections)) {
      throw new Error('Template schema not available');
    }

    // Hide static review elements
    if (staticTabs) staticTabs.style.display = 'none';
    staticSecs.forEach(k => {
      const s = $(`rsec-${k}`);
      if (s) s.style.display = 'none';
    });

    // Show dynamic elements
    if (dynTabsContainer) dynTabsContainer.style.display = 'flex';
    if (dynContentContainer) dynContentContainer.style.display = 'block';

    const tabs = tpl.tabs || tpl.sections || [];
    const currentRole = getCurrentUserRole();
    const isFieldWorker = currentRole === 'worker';
    const identityKeys = new Set([
      'person_name', 'name', 'full_name', 'age', 'gender', 'dob', 'date_of_birth',
      'mobile_number', 'mobile', 'phone', 'address', 'admission_id', 'moc_doc_id',
      'id_num', 'institution_name', 'affiliation_type', 'year_of_study',
      'course_department', 'section', 'shift', 'guardian_spouse_name', 'marital_status',
      'father_name', 'mother_name', 'class', 'roll_number'
    ]);

    // Build Tab Buttons
    if (dynTabsContainer) {
      dynTabsContainer.innerHTML = tabs.map((tab, idx) => `
        <button class="review-tab-btn ${idx === 0 ? 'active' : ''}" 
                data-tab="${escapeHtml(tab.id)}" 
                id="dytab-${escapeHtml(tab.id)}" 
                onclick="window.app.switchDynamicReviewTab('${escapeHtml(tab.id)}')">
          ${idx + 1}. ${escapeHtml(tab.title || tab.id)}
        </button>
      `).join('');
    }

    const parseJsonObj = (val, fallback = {}) => {
      let cur = val;
      for (let i = 0; i < 2; i++) {
        if (typeof cur === 'string') {
          try { cur = JSON.parse(cur); } catch (_) { return fallback; }
        } else {
          break;
        }
      }
      return (cur && typeof cur === 'object') ? cur : fallback;
    };

    // Value helper
    const getDynVal = (key) => {
      const attrs = parseJsonObj(record.attributes, null);
      if (attrs && attrs[key] !== undefined && attrs[key] !== null) {
        return attrs[key];
      }
      if (record[key] !== undefined && record[key] !== null) {
        return record[key];
      }
      const sr = parseJsonObj(record.structured_record, {});
      for (const grp of Object.values(sr)) {
        if (grp && typeof grp === 'object' && grp[key] !== undefined) {
          const v = grp[key];
          if (typeof v === 'object' && v !== null && v.value !== undefined) return v.value;
          return v;
        }
      }
      if (key === 'class_and_section') {
        for (const ak of ['class_section', 'std_and_sec', 'year_of_study', 'class']) {
          if (record[ak]) return record[ak];
          for (const grp of Object.values(sr)) {
            if (grp && typeof grp === 'object' && grp[ak]) {
              const v = grp[ak];
              return (typeof v === 'object' && v !== null && v.value !== undefined) ? v.value : v;
            }
          }
        }
        const c = record.class || sr.personal_information?.course_dept?.value || sr.personal_information?.course_dept;
        const s = record.section || sr.personal_information?.section?.value || sr.personal_information?.section;
        if (c && s) return `${c}-${s}`;
        if (c) return c;
        if (s) return s;
      }
      return '';
    };

    const uncertainList = record.uncertain_fields || [];

    // Build Section Contents
    if (dynContentContainer) {
      dynContentContainer.innerHTML = tabs.map((tab, idx) => {
        const fieldsHtml = (tab.fields || []).map(f => {
          const rawVal = getDynVal(f.key);
          const valStr = rawVal !== null && rawVal !== undefined ? String(rawVal) : '';
          const isUncertain = uncertainList.includes(f.key);
          const disAttr = '';
          const reqAttr = f.required ? 'required' : '';
          const warnBadge = isUncertain
            ? `<span class="field-badge-warn" style="display:inline-flex; margin-left:6px;">Check value</span>`
            : '';

          let inputWidget = '';
          const fType = (f.type || 'text').toLowerCase();

          if (['option_list', 'select', 'single_choice'].includes(fType) && Array.isArray(f.options) && f.options.length > 0) {
            const opts = f.options.map(opt => {
              const optLow = opt.toLowerCase();
              const valLow = valStr.toLowerCase();
              const isGenderMatch = f.key === 'gender' && ((optLow.startsWith('f') && valLow.startsWith('f')) || (optLow.startsWith('m') && valLow.startsWith('m')));
              const sel = (opt === valStr || optLow === valLow || isGenderMatch) ? 'selected' : '';
              return `<option value="${escapeHtml(opt)}" ${sel}>${escapeHtml(opt)}</option>`;
            }).join('');
            inputWidget = `<select class="form-control" id="dyn-field-${escapeHtml(f.key)}" ${disAttr}>
              <option value="">-- Select --</option>
              ${opts}
            </select>`;
          } else if (fType === 'boolean' || fType === 'signature_present') {
            const isChecked = ['yes', 'true', '1', 'present', 'signed'].includes(valStr.toLowerCase());
            inputWidget = `
              <div style="display:flex; align-items:center; gap:8px; margin-top:4px;">
                <input type="checkbox" id="dyn-field-${escapeHtml(f.key)}" ${isChecked ? 'checked' : ''} ${disAttr} style="width:18px;height:18px;accent-color:#16A34A;cursor:pointer;">
                <span style="font-size:13px; color:var(--ink);">${escapeHtml(f.label || f.key)}</span>
              </div>
            `;
          } else if (fType === 'free_text' || fType === 'textarea') {
            inputWidget = `<textarea class="form-control" id="dyn-field-${escapeHtml(f.key)}" rows="3" ${disAttr} ${reqAttr} placeholder="${escapeHtml(f.label || '')}">${escapeHtml(valStr)}</textarea>`;
          } else if (fType === 'number') {
            inputWidget = `<input type="number" class="form-control" id="dyn-field-${escapeHtml(f.key)}" value="${escapeHtml(valStr)}" ${disAttr} ${reqAttr} placeholder="${escapeHtml(f.label || '')}">`;
          } else if (fType === 'date') {
            inputWidget = `<input type="text" class="form-control" id="dyn-field-${escapeHtml(f.key)}" value="${escapeHtml(valStr)}" placeholder="DD/MM/YYYY" ${disAttr} ${reqAttr}>`;
          } else {
            inputWidget = `<input type="text" class="form-control" id="dyn-field-${escapeHtml(f.key)}" value="${escapeHtml(valStr)}" ${disAttr} ${reqAttr} placeholder="${escapeHtml(f.label || '')}">`;
          }

          return `
            <div style="margin-bottom:14px;">
              <label for="dyn-field-${escapeHtml(f.key)}" style="display:flex; align-items:center; justify-content:space-between; font-size:12.5px; font-weight:600; color:var(--ink); margin-bottom:4px;">
                <span>${escapeHtml(f.label || f.key)} ${f.required ? '<span style="color:#DC2626;">*</span>' : ''}</span>
                ${warnBadge}
              </label>
              ${inputWidget}
            </div>
          `;
        }).join('');

        return `
          <div class="review-section ${idx === 0 ? 'active' : ''}" id="dyn-sec-${escapeHtml(tab.id)}" data-tab="${escapeHtml(tab.id)}">
            <h4 style="margin:0 0 14px; font-size:14px; color:var(--ink);">${escapeHtml(tab.title || tab.id)}</h4>
            ${fieldsHtml}
          </div>
        `;
      }).join('');
    }

    // Role adaptation for Approve button
    const apprBtn = $('approve-btn');
    if (apprBtn) {
      apprBtn.style.display = '';
      if (isFieldWorker) {
        apprBtn.innerHTML = `
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
          Approve & Complete
        `;
      } else {
        apprBtn.innerHTML = `
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
          Approve & Finalize Record
        `;
      }
    }

    if (tabs.length > 0) {
      switchDynamicReviewTab(tabs[0].id);
    }
    evaluateAndApplyFieldHighlighting(record);
    attachReviewFieldEventListeners();
    return true;
  } catch (err) {
    console.warn('Dynamic template review rendering failed, falling back to static review tabs:', err);
    renderStaticReview(record);
    return false;
  }
}

export function renderStaticReview(record) {
  const dynTabsContainer = $('dynamic-review-tabs');
  const dynContentContainer = $('dynamic-review-content');
  const staticTabs = $('static-review-tabs');
  const staticSecs = ['personal', 'vitals', 'medical', 'family', 'health', 'system', 'vision', 'referral'];

  if (dynTabsContainer) dynTabsContainer.style.display = 'none';
  if (dynContentContainer) dynContentContainer.style.display = 'none';
  if (staticTabs) staticTabs.style.display = 'flex';
  staticSecs.forEach(k => {
    const s = $(`rsec-${k}`);
    if (s) s.style.display = '';
  });

  const parseJsonObj = (val, fallback = {}) => {
    let cur = val;
    for (let i = 0; i < 2; i++) {
      if (typeof cur === 'string') {
        try { cur = JSON.parse(cur); } catch (_) { return fallback; }
      } else {
        break;
      }
    }
    return (cur && typeof cur === 'object') ? cur : fallback;
  };

  // Populate Fields from structured_record (hydrate stringified JSON if returned raw)
  const parsedSr = parseJsonObj(record.structured_record, {});
  const parsedOrig = parseJsonObj(record.original_ai_extraction, {});
  const sr = (parsedSr && Object.keys(parsedSr).length > 0)
    ? parsedSr
    : parsedOrig;
  const p_info = sr.personal_information || {};
  const m_hist = sr.medical_history || {};
  const f_hist = sr.family_history || {};
  const h_asmt = sr.health_assessment || {};
  const s_exam = sr.system_examination || sr.systemic_examination || {};
  const vis = sr.vision || {};
  const den = sr.dental || {};
  const ref = sr.referral || {};

  const getVal = (grp, key, fallback = '') => {
    if (!grp || !grp[key]) return fallback;
    const v = grp[key];
    if (typeof v === 'object' && v !== null) return v.value !== undefined && v.value !== null ? v.value : fallback;
    return v || fallback;
  };

  const getDetails = (grp, key) => {
    if (!grp || !grp[key]) return '';
    const v = grp[key];
    if (typeof v === 'object' && v !== null) return v.details || v.relationship || v.notes || '';
    return '';
  };

  // Tab 1: Personal
  if ($('rev-name')) $('rev-name').value = getVal(p_info, 'full_name', record.person_name || '');
  if ($('rev-age')) $('rev-age').value = getVal(p_info, 'age', record.age || '');
  if ($('rev-age-unknown-banner')) {
    const pscreen = record.paediatric_screening || {};
    const ageVal = $('rev-age') ? $('rev-age').value.trim() : '';
    const isIncomplete = pscreen.screening_status === 'incomplete' || (!ageVal && !record.age);
    $('rev-age-unknown-banner').style.display = isIncomplete ? 'block' : 'none';
  }
  if ($('rev-gender')) {
    const gRaw = String(getVal(p_info, 'gender', record.gender || '')).trim().toLowerCase();
    if (gRaw.startsWith('f') || gRaw === 'girl' || gRaw === 'woman') {
      $('rev-gender').value = 'Female';
    } else if (gRaw.startsWith('m') || gRaw === 'boy' || gRaw === 'man') {
      $('rev-gender').value = 'Male';
    } else if (gRaw.startsWith('o')) {
      $('rev-gender').value = 'Other';
    } else {
      $('rev-gender').value = getVal(p_info, 'gender', record.gender || '');
    }
  }
  if ($('rev-blood-group')) $('rev-blood-group').value = getVal(p_info, 'blood_group', record.blood_group || '');
  if ($('rev-dob')) $('rev-dob').value = getVal(p_info, 'dob', record.dob || '');
  if ($('rev-exam-date')) $('rev-exam-date').value = getVal(h_asmt, 'exam_date', getVal(h_asmt, 'examination_date', record.exam_date || record.examination_date || ''));
  if ($('rev-age')) {
    delete $('rev-age').dataset.autoCalculated;
    if (!$('rev-age').value.trim() && $('rev-dob') && $('rev-dob').value.trim()) {
      const refDateStr = ($('rev-exam-date') && $('rev-exam-date').value.trim()) || new Date().toLocaleDateString('en-GB');
      const ageRes = calculateCompletedAge($('rev-dob').value.trim(), refDateStr);
      if (ageRes && ageRes.age !== null) {
        $('rev-age').value = String(ageRes.age);
        $('rev-age').dataset.autoCalculated = '1';
        if ($('rev-age-unknown-banner')) $('rev-age-unknown-banner').style.display = 'none';
      }
    }
  }
  if ($('rev-doc-id')) $('rev-doc-id').value = getVal(p_info, 'doc_id', record.moc_doc_id || '');
  if ($('rev-adm-id')) $('rev-adm-id').value = getVal(p_info, 'admission_id', record.admission_id || '');
  const resolveClassSecVal = () => {
    let v = getVal(p_info, 'class_and_section',
      getVal(p_info, 'class_section',
        getVal(p_info, 'std_and_sec',
          getVal(sr, 'class_and_section',
            getVal(sr, 'class_section',
              getVal(record, 'class_and_section',
                getVal(record, 'class_section',
                  getVal(record, 'std_and_sec',
                    getVal(record.fields || {}, 'class_and_section', '')))))))));
    if (!v) {
      const c = getVal(p_info, 'course_dept', getVal(p_info, 'year_of_study', getVal(sr, 'class', getVal(record, 'class', ''))));
      const s = getVal(p_info, 'section', getVal(sr, 'section', getVal(record, 'section', '')));
      if (c && s) v = `${c}-${s}`;
      else if (c) v = c;
      else if (s) v = s;
    }
    return v;
  };
  if ($('rev-class-and-section')) $('rev-class-and-section').value = resolveClassSecVal();
  if ($('rev-school')) $('rev-school').value = getVal(p_info, 'school_college_name', record.school_name || '');
  if ($('rev-parent-name')) $('rev-parent-name').value = getVal(p_info, 'parent_spouse_name', getVal(p_info, 'parent_name', getVal(p_info, 'parent_or_spouse', record.parent_guardian_name || record.parent_spouse_name || '')));
  if ($('rev-mobile')) $('rev-mobile').value = getVal(p_info, 'mobile_number', record.mobile_number || '');
  if ($('rev-email')) $('rev-email').value = getVal(p_info, 'email', getVal(p_info, 'parent_email', record.email || record.parent_email || ''));
  if ($('rev-address')) $('rev-address').value = getVal(p_info, 'address', record.address || '');

  // Tab 2: Vitals & ATR
  if ($('rev-height')) $('rev-height').value = getVal(h_asmt, 'height_cm', record.height || '');
  if ($('rev-weight')) $('rev-weight').value = getVal(h_asmt, 'weight_kg', record.weight || '');
  const paedData = sr.paediatric_growth || sr.paediatric_screening || {};
  let bmiInit = getVal(h_asmt, 'bmi', getVal(paedData, 'bmi', getVal(sr, 'bmi', record.bmi || '')));
  if (!bmiInit) {
    const hTmp = parseFloat(getVal(h_asmt, 'height_cm', record.height || ''));
    const wTmp = parseFloat(getVal(h_asmt, 'weight_kg', record.weight || ''));
    if (!isNaN(hTmp) && !isNaN(wTmp) && hTmp > 30 && wTmp > 1) {
      bmiInit = (wTmp / Math.pow(hTmp / 100, 2)).toFixed(1);
    }
  }
  if ($('rev-bmi')) $('rev-bmi').value = bmiInit;
  if ($('rev-bp')) $('rev-bp').value = getVal(h_asmt, 'blood_pressure_mmhg', record.blood_pressure || '');
  if ($('rev-pulse')) $('rev-pulse').value = getVal(h_asmt, 'pulse_bpm', record.pulse || '');
  if ($('rev-rbs')) $('rev-rbs').value = getVal(h_asmt, 'random_blood_sugar_mgdl', '');
  if ($('rev-waist')) $('rev-waist').value = getVal(h_asmt, 'waist_circumference_cm', getVal(h_asmt, 'waist_cm', getVal(h_asmt, 'waist', record.waist_circumference || '')));
  if ($('rev-vital-signs-status')) $('rev-vital-signs-status').value = getVal(h_asmt, 'vital_signs_status', getVal(sr, 'vital_signs_status', record.vital_signs_status || ''));
  if ($('rev-vital-signs-details')) $('rev-vital-signs-details').value = getVal(h_asmt, 'vital_signs_details', getDetails(h_asmt, 'vital_signs_status') || getVal(sr, 'vital_signs_details', record.vital_signs_details || ''));
  const rawAtr = getVal(paedData, 'atr_degrees', getVal(paedData, 'spinal_caliper_atr', getVal(h_asmt, 'atr_degrees', getVal(h_asmt, 'spinal_caliper_atr', record.spinal_caliper_atr ?? record.atr ?? ''))));
  if ($('rev-atr')) $('rev-atr').value = rawAtr ? String(rawAtr).replace(/[^0-9.]/g, '') : '';

  // Tab 3: Medical History
  const formatMed = (k) => {
    const v = getVal(m_hist, k, '');
    const d = getDetails(m_hist, k);
    if (v && d && !String(v).toLowerCase().includes(String(d).toLowerCase())) return `${v} — ${d}`;
    return v || d;
  };
  const formatMedMulti = (keys, fallback = '') => {
    for (const k of keys) {
      const res = formatMed(k);
      if (res) return res;
      const top = getVal(sr, k, '');
      if (top) return top;
    }
    return fallback;
  };
  if ($('rev-allergies')) $('rev-allergies').value = formatMedMulti(['known_allergies', 'allergies'], record.known_allergies || '');
  if ($('rev-surgery')) $('rev-surgery').value = formatMedMulti(['previous_surgery_hospitalization', 'past_surgery']);
  if ($('rev-medications')) $('rev-medications').value = formatMedMulti(['current_previous_medications', 'current_medication', 'medications'], record.current_medication || '');
  if ($('rev-vaccinated')) $('rev-vaccinated').value = formatMedMulti(['vaccinated_for_age', 'immunization_status'], record.vaccinated_for_age || record.immunization_status || '');
  if ($('rev-behaviour')) $('rev-behaviour').value = formatMedMulti(['behaviour_concerns']);
  if ($('rev-other-medical')) $('rev-other-medical').value = formatMedMulti(['other_medical_issues']);
  if ($('rev-abdominal')) $('rev-abdominal').value = formatMed('abdominal_pain_indigestion_constipation');
  if ($('rev-ent')) $('rev-ent').value = formatMed('skin_hair_ear_nose_problems');
  if ($('rev-activity')) $('rev-activity').value = formatMed('physical_activity');

  // Social History (Alcohol / Smoking) - suppressed for paediatric screening records
  const isPaedRecord = (record.target_group === 'paediatric' || Boolean(record.is_paediatric) || record.target_group === 'school_health' || record.form_family === 'paediatric' || !record.target_group);
  const socialVal = formatMed('social_history');
  if ($('rev-social')) $('rev-social').value = isPaedRecord ? (socialVal || 'N/A (Pediatric Screening)') : socialVal;
  if ($('rev-social-container')) {
    $('rev-social-container').style.display = isPaedRecord ? 'none' : 'block';
  }

  // Tab 4: Family History
  const famAdults = getVal(f_hist, 'family_adults_count', getVal(sr, 'family_adults_count', record.family_adults_count || ''));
  const famMinors = getVal(f_hist, 'family_minors_count', getVal(sr, 'family_minors_count', record.family_minors_count || ''));
  let famTotal = getVal(f_hist, 'immediate_family_count', getVal(sr, 'immediate_family_count', record.immediate_family_count || ''));
  if (!famTotal && famAdults !== '' && famMinors !== '') {
    const aNum = parseInt(famAdults, 10);
    const mNum = parseInt(famMinors, 10);
    if (!isNaN(aNum) && !isNaN(mNum)) famTotal = String(aNum + mNum);
  }
  if ($('rev-fam-adults')) $('rev-fam-adults').value = famAdults;
  if ($('rev-fam-minors')) $('rev-fam-minors').value = famMinors;
  if ($('rev-fam-total')) $('rev-fam-total').value = famTotal;
  if ($('rev-pediatrician')) $('rev-pediatrician').value = getVal(f_hist, 'pediatrician_name', getVal(sr, 'pediatrician_name', record.pediatrician_name || ''));

  const formatFam = (k) => {
    const v = getVal(f_hist, k, '');
    const d = getDetails(f_hist, k);
    return (v && d) ? `${v} (${d})` : (v || d);
  };
  if ($('rev-fam-diabetes')) $('rev-fam-diabetes').value = formatFam('diabetes');
  if ($('rev-fam-hypertension')) $('rev-fam-hypertension').value = formatFam('hypertension');
  if ($('rev-fam-heart')) $('rev-fam-heart').value = formatFam('heart_disease');
  if ($('rev-fam-thyroid')) $('rev-fam-thyroid').value = formatFam('thyroid');
  if ($('rev-fam-asthma')) $('rev-fam-asthma').value = formatFam('asthma');
  if ($('rev-fam-other')) $('rev-fam-other').value = formatFam('other_conditions');

  // Tab 5: Health Assessment
  if ($('rev-gait-status')) $('rev-gait-status').value = getVal(s_exam, 'gait_status', getVal(h_asmt, 'gait_status', getVal(sr, 'gait_status', record.gait_status || '')));
  if ($('rev-gait-details')) $('rev-gait-details').value = getVal(s_exam, 'gait_details', getVal(h_asmt, 'gait_details', getDetails(s_exam, 'gait_status') || getVal(sr, 'gait_details', record.gait_details || '')));
  if ($('rev-pallor')) $('rev-pallor').value = getVal(h_asmt, 'pallor', '');
  if ($('rev-icterus')) $('rev-icterus').value = getVal(h_asmt, 'icterus', '');
  if ($('rev-cyanosis')) $('rev-cyanosis').value = getVal(h_asmt, 'cyanosis', '');
  if ($('rev-edema')) $('rev-edema').value = getVal(h_asmt, 'edema', '');
  if ($('rev-clubbing')) $('rev-clubbing').value = getVal(h_asmt, 'clubbing', '');
  if ($('rev-lymph')) $('rev-lymph').value = getVal(h_asmt, 'lymphadenopathy', '');
  if ($('rev-ecg')) $('rev-ecg').value = getVal(h_asmt, 'ecg_notes', '');
  if ($('rev-echo')) $('rev-echo').value = getVal(h_asmt, 'echo_notes', '');

  // Tab 6: Systemic & ENT
  if ($('rev-sys-rs')) $('rev-sys-rs').value = getVal(s_exam, 'respiratory_system', '');
  if ($('rev-sys-cvs')) $('rev-sys-cvs').value = getVal(s_exam, 'cardiovascular_system', '');

  let rawAbd = getVal(s_exam, 'abdomen', '');
  if (rawAbd) {
    rawAbd = rawAbd.replace(/\bexisting\b/gi, '').replace(/\(\s*\)/g, '').trim();
    rawAbd = rawAbd.replace(/\b(and|or)\s*$/i, '').trim();
    rawAbd = rawAbd.replace(/[,;\-\s]+$/, '').trim();
    if (/^nad$/i.test(rawAbd)) {
      rawAbd = 'NAD';
    } else if (/^normal$/i.test(rawAbd) || (/normal/i.test(rawAbd) && /nad/i.test(rawAbd)) || /^soft,?\s*non-?tender/i.test(rawAbd)) {
      rawAbd = 'Normal';
    }
  }
  if ($('rev-sys-abdomen')) $('rev-sys-abdomen').value = rawAbd;

  let rawCns = getVal(s_exam, 'central_nervous_system', '');
  if (rawCns) {
    rawCns = rawCns.replace(/\(\s*\)/g, '').trim();
    rawCns = rawCns.replace(/\b(and|or)\s*$/i, '').trim();
    rawCns = rawCns.replace(/[,;\-\s]+$/, '').trim();
    if (/^nad$/i.test(rawCns)) {
      rawCns = 'NAD';
    } else if (/^normal$/i.test(rawCns) || (/normal/i.test(rawCns) && /nad/i.test(rawCns)) || /^conscious\s*(and|&)?\s*oriented/i.test(rawCns)) {
      rawCns = 'Normal';
    }
  }
  if ($('rev-sys-cns')) $('rev-sys-cns').value = rawCns;

  // Helper: combine status + exact abnormality detail; never default blank ENT fields to Normal
  const formatSystemEnt = (keys, fallback = '') => {
    for (const k of keys) {
      const raw = s_exam ? s_exam[k] : undefined;
      if (raw && typeof raw === 'object') {
        const v = String(raw.value ?? '').trim();
        const d = String(raw.details ?? raw.notes ?? '').trim();
        if (d && (!v || /^(abnormal|yes|present|other[s]?)$/i.test(v))) return d;
        if (v && d && !v.toLowerCase().includes(d.toLowerCase())) return `${v} — ${d}`;
        if (v) return v;
      } else if (raw !== undefined && raw !== null && String(raw).trim()) {
        return String(raw).trim();
      }
      const topVal = getVal(sr, k, '');
      if (topVal) return topVal;
    }
    return fallback;
  };

  // ENT 4 Independent Fields (Otoscopy RE/LE, Nose, Throat)
  const otoRear = formatSystemEnt(['otoscope_right_ear', 'otoscopy_right_ear'], record.otoscopy_right || record.otoscope_right_ear || '');
  const otoLear = formatSystemEnt(['otoscope_left_ear', 'otoscopy_left_ear'], record.otoscopy_left || record.otoscope_left_ear || '');
  const sysNose = formatSystemEnt(['sys_nose', 'nose'], record.sys_nose || '');
  const sysThroat = formatSystemEnt(['sys_throat', 'throat'], record.sys_throat || '');

  if ($('rev-ent-rear')) $('rev-ent-rear').value = otoRear;
  if ($('rev-ent-lear')) $('rev-ent-lear').value = otoLear;
  if ($('rev-ent-nose')) $('rev-ent-nose').value = sysNose;
  if ($('rev-ent-throat')) $('rev-ent-throat').value = sysThroat;

  const entVal = [otoRear, otoLear, sysNose, sysThroat].filter(Boolean).join(' | ') || getVal(s_exam, 'ent', '') || getVal(s_exam, 'ear', '') || record.otoscopy_findings || '';
  if ($('rev-sys-ent')) $('rev-sys-ent').value = entVal;
  const skinVal = formatSystemEnt(['skin', 'sys_skin'], '');
  if ($('rev-sys-skin')) $('rev-sys-skin').value = skinVal;
  const hairVal = formatSystemEnt(['hair', 'sys_hair'], '');
  if ($('rev-sys-hair')) $('rev-sys-hair').value = hairVal;

  const sysOthersVal = getVal(s_exam, 'sys_other_systems', getVal(s_exam, 'others', getVal(sr, 'sys_other_systems', record.sys_other_systems || '')));
  if ($('rev-sys-others')) $('rev-sys-others').value = sysOthersVal;

  // Tab 6: Vision & Dental
  if ($('rev-va-right')) $('rev-va-right').value = getVal(vis, 'distant_vision_right', getVal(vis, 'right_eye', getVal(vis, 'vision_distant_right', record.vision_distant_right || '')));
  if ($('rev-va-left')) $('rev-va-left').value = getVal(vis, 'distant_vision_left', getVal(vis, 'left_eye', getVal(vis, 'vision_distant_left', record.vision_distant_left || '')));
  if ($('rev-vision-category')) $('rev-vision-category').value = getVal(vis, 'vision_category', getVal(vis, 'vision_aid_status', getVal(vis, 'vision_type', record.vision_aid_status || record.vision_category || '')));
  if ($('rev-dental-status')) $('rev-dental-status').value = getVal(den, 'normal', getVal(den, 'dental_status', getVal(den, 'dental', '')));
  if ($('rev-dental-abnormality')) $('rev-dental-abnormality').value = getVal(den, 'abnormality', getVal(den, 'dental_abnormality', record.dental_abnormality || ''));
  if ($('rev-dental-advice')) $('rev-dental-advice').value = getVal(den, 'advice', getVal(den, 'dental_advice', ''));

  // Tab 7: Referral & Doctor Notes
  if ($('rev-doctor-advice')) $('rev-doctor-advice').value = getVal(ref, 'doctor_advice', getVal(sr, 'doctor_advice', record.doctor_advice || ''));
  if ($('rev-referral')) $('rev-referral').value = getVal(ref, 'specialist_referred_to', record.referral_details || '');
  if ($('rev-doc-sign')) $('rev-doc-sign').value = getVal(ref, 'doctor_signature_present', '');
  if ($('rev-doctor-notes')) $('rev-doctor-notes').value = record.reviewer_notes || '';

  // Uncertain fields badges
  const rawUncertain = parseJsonObj(record.uncertain_fields, []);
  const uncertain = Array.isArray(rawUncertain) ? rawUncertain : [];
  if ($('badge-name')) $('badge-name').style.display = uncertain.includes('person_name') ? 'inline-flex' : 'none';
  if ($('badge-bp')) $('badge-bp').style.display = uncertain.includes('blood_pressure') ? 'inline-flex' : 'none';
  if ($('badge-allergies')) $('badge-allergies').style.display = uncertain.includes('known_allergies') ? 'inline-flex' : 'none';
  if ($('badge-dob')) $('badge-dob').style.display = (uncertain.includes('dob') || uncertain.includes('date_of_birth')) ? 'inline-flex' : 'none';
  if ($('badge-exam-date')) $('badge-exam-date').style.display = (uncertain.includes('exam_date') || uncertain.includes('examination_date')) ? 'inline-flex' : 'none';
  if ($('badge-age')) $('badge-age').style.display = (uncertain.includes('age') || uncertain.includes('age_years')) ? 'inline-flex' : 'none';

  // Consent Gating initialization
  const consentGiven = (record.consent_given !== 0 && record.consent_given !== false) &&
    (getVal(p_info, 'consent_screening', '') !== 'No');
  if ($('rev-consent-screening')) $('rev-consent-screening').checked = consentGiven;
  onConsentChanged();

  // Focused Bounding Box Crop rendering
  renderFocusedCropSnippets(record);

  // Keep all extracted review attributes editable by both Admin and Field Worker for cross-check corrections
  const currentRole = getCurrentUserRole();
  const isFieldWorker = currentRole === 'worker';
  const reviewInputs = document.querySelectorAll('#review input, #review select, #review textarea');
  reviewInputs.forEach(el => {
    if (!el.id) return;
    el.disabled = false;
    el.style.opacity = '1';
    el.style.cursor = '';
    el.style.backgroundColor = '';
  });

  const apprBtn = $('approve-btn');
  if (apprBtn) {
    apprBtn.style.display = '';
    if (isFieldWorker) {
      apprBtn.innerHTML = `
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
          Approve & Complete
        `;
    } else {
      apprBtn.innerHTML = `
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
          Approve & Bill Paper
        `;
    }
  }


  evaluateAndApplyFieldHighlighting(record);
  updateAssessmentVitalsSummary();
  attachReviewFieldEventListeners();
  switchReviewTab('personal');
}


export function onConsentChanged() {
  const isConsentGiven = $('rev-consent-screening')?.checked ?? true;
  const alertWithheld = $('alert-consent-withheld');
  const approveBtn = $('approve-btn');
  if (alertWithheld) {
    alertWithheld.style.display = isConsentGiven ? 'none' : 'block';
  }
  if (approveBtn) {
    if (!isConsentGiven) {
      approveBtn.disabled = true;
      approveBtn.title = "Consent Withheld: Patient or parental consent is required before approval.";
    } else {
      approveBtn.disabled = false;
      approveBtn.title = "";
    }
  }
}

export async function renderFocusedCropSnippets(record) {
  if (!record) return;
  const uncertain = record.uncertain_fields || [];
  let p1Src = record.page1_url || record.page1_preview || $('review-p1-img')?.src;
  let p2Src = record.page2_url || record.page2_preview || $('review-p2-img')?.src;

  if (p1Src) {
    try {
      p1Src = await getFileBlobUrl(p1Src);
    } catch (err) {
      console.warn('Could not resolve blob URL for page 1 snippet:', err);
    }
  }
  if (p2Src) {
    try {
      p2Src = await getFileBlobUrl(p2Src);
    } catch (err) {
      console.warn('Could not resolve blob URL for page 2 snippet:', err);
    }
  }

  const fieldCropDefs = {
    'person_name': { canvasId: 'crop-canvas-name', boxId: 'crop-preview-name', src: p1Src, region: { x: 0.08, y: 0.04, w: 0.55, h: 0.05 } },
    'blood_pressure': { canvasId: 'crop-canvas-bp', boxId: 'crop-preview-bp', src: p2Src, region: { x: 0.08, y: 0.16, w: 0.40, h: 0.06 } },
    'known_allergies': { canvasId: 'crop-canvas-allergies', boxId: 'crop-preview-allergies', src: p1Src, region: { x: 0.08, y: 0.38, w: 0.50, h: 0.06 } },
    'dob': { canvasId: 'crop-canvas-dob', boxId: 'crop-preview-dob', src: p1Src, region: { x: 0.48, y: 0.08, w: 0.44, h: 0.05 } },
    'date_of_birth': { canvasId: 'crop-canvas-dob', boxId: 'crop-preview-dob', src: p1Src, region: { x: 0.48, y: 0.08, w: 0.44, h: 0.05 } },
    'exam_date': { canvasId: 'crop-canvas-exam-date', boxId: 'crop-preview-exam-date', src: p2Src, region: { x: 0.52, y: 0.02, w: 0.42, h: 0.05 } },
    'examination_date': { canvasId: 'crop-canvas-exam-date', boxId: 'crop-preview-exam-date', src: p2Src, region: { x: 0.52, y: 0.02, w: 0.42, h: 0.05 } }
  };

  Object.entries(fieldCropDefs).forEach(([fieldKey, def]) => {
    const box = $(def.boxId);
    const canvas = $(def.canvasId);
    if (!box || !canvas) return;

    if (uncertain.includes(fieldKey) && def.src) {
      box.style.display = 'block';
      const img = new Image();
      if (!def.src.startsWith('blob:') && !def.src.startsWith('data:')) {
        img.crossOrigin = 'anonymous';
      }
      img.onload = () => {
        const sx = def.region.x * img.naturalWidth;
        const sy = def.region.y * img.naturalHeight;
        const sw = def.region.w * img.naturalWidth;
        const sh = def.region.h * img.naturalHeight;
        canvas.width = Math.min(sw, 480);
        canvas.height = Math.round(canvas.width * (sh / sw));
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
      };
      img.onerror = (e) => {
        console.warn(`Failed loading image snippet for ${fieldKey}:`, e);
      };
      img.src = def.src;
    } else {
      box.style.display = 'none';
    }
  });
}

// ---------------------------------------------------------------------------
// Clinical Date & Completed Age Calculation Engine
// ---------------------------------------------------------------------------

export function parseClinicalDate(dateStr) {
  if (!dateStr || typeof dateStr !== 'string') {
    return { date: null, isAmbiguous: false, raw: '', error: 'Empty date' };
  }
  const s = dateStr.trim();
  if (!s || ['none', 'null', 'nil', 'n/a', 'na', 'unknown', '???'].includes(s.toLowerCase())) {
    return { date: null, isAmbiguous: false, raw: s, error: 'Unspecified' };
  }

  // ISO format: YYYY-MM-DD or YYYY/MM/DD
  const isoMatch = s.match(/^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$/);
  if (isoMatch) {
    const yr = parseInt(isoMatch[1], 10);
    const mo = parseInt(isoMatch[2], 10);
    const dy = parseInt(isoMatch[3], 10);
    const maxYr = new Date().getFullYear() + 1;
    if (yr >= 1900 && yr <= maxYr && mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31) {
      const d = new Date(yr, mo - 1, dy);
      if (d.getFullYear() === yr && d.getMonth() === mo - 1 && d.getDate() === dy) {
        return { date: d, isAmbiguous: false, raw: s, error: null };
      }
    }
    return { date: null, isAmbiguous: false, raw: s, error: 'Invalid calendar date' };
  }

  // Clinical format: DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY
  const parts = s.split(/[-/.]/);
  if (parts.length === 3) {
    const p0 = parts[0].trim();
    const p1 = parts[1].trim();
    const p2 = parts[2].trim();

    if (/^\d{1,2}$/.test(p0) && /^\d{1,2}$/.test(p1) && /^\d{2,4}$/.test(p2)) {
      const v0 = parseInt(p0, 10);
      const v1 = parseInt(p1, 10);
      let yr = parseInt(p2, 10);
      if (p2.length === 2) {
        yr = yr <= 50 ? 2000 + yr : 1900 + yr;
      }

      let isAmbiguous = false;
      let dy = v0;
      let mo = v1;

      if (v0 <= 12 && v1 > 12 && v1 <= 31) {
        // Inadvertent MM/DD format
        isAmbiguous = true;
        dy = v1;
        mo = v0;
      } else if (v0 <= 12 && v1 <= 12 && v0 !== v1) {
        // Both <= 12: DD/MM is standard in Indian records, but flagged for human verification
        isAmbiguous = true;
      }

      if (mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31 && yr >= 1900 && yr <= 2100) {
        const d = new Date(yr, mo - 1, dy);
        if (d.getFullYear() === yr && d.getMonth() === mo - 1 && d.getDate() === dy) {
          return { date: d, isAmbiguous, raw: s, error: null };
        }
      }
    }
  }

  return { date: null, isAmbiguous: false, raw: s, error: 'Unrecognized date format' };
}

export function calculateCompletedAge(dobStr, examDateStr) {
  const pDob = parseClinicalDate(dobStr);
  const pExam = parseClinicalDate(examDateStr);

  if (!pDob.date || !pExam.date) {
    return {
      age: null,
      error: !pDob.date && !pExam.date ? 'Both DOB and examination date required' :
        (!pDob.date ? 'Valid DOB required' : 'Valid examination date required'),
      isAmbiguous: pDob.isAmbiguous || pExam.isAmbiguous
    };
  }

  if (pExam.date < pDob.date) {
    return {
      age: null,
      error: 'Examination date precedes date of birth',
      isAmbiguous: pDob.isAmbiguous || pExam.isAmbiguous
    };
  }

  let years = pExam.date.getFullYear() - pDob.date.getFullYear();
  const m = pExam.date.getMonth() - pDob.date.getMonth();
  if (m < 0 || (m === 0 && pExam.date.getDate() < pDob.date.getDate())) {
    years--;
  }

  return {
    age: Math.max(0, years),
    error: null,
    isAmbiguous: pDob.isAmbiguous || pExam.isAmbiguous
  };
}

// ---------------------------------------------------------------------------
// Paediatric Screening Tables (IAP 2015 LMS + AAP CPG 2017 BP Reference)
// ---------------------------------------------------------------------------

const IAP_LMS_BMI = {
  'M': {
    2: [-0.3521, 16.4370, 0.08262],
    3: [-0.4855, 15.9731, 0.08090],
    4: [-0.6164, 15.6265, 0.07938],
    5: [-0.6498, 15.4425, 0.07777],
    6: [-1.1623, 15.4176, 0.08007],
    7: [-1.5696, 15.4654, 0.08268],
    8: [-1.9218, 15.6398, 0.08568],
    9: [-2.1422, 15.9090, 0.08963],
    10: [-2.2032, 16.2531, 0.09316],
    11: [-2.1760, 16.7030, 0.09645],
    12: [-2.0652, 17.2190, 0.09942],
    13: [-1.9057, 17.7574, 0.10154],
    14: [-1.7480, 18.3241, 0.10295],
    15: [-1.6090, 18.8498, 0.10352],
    16: [-1.5135, 19.3057, 0.10329],
    17: [-1.4735, 19.6930, 0.10260],
    18: [-1.5044, 19.9925, 0.10137],
  },
  'F': {
    2: [-0.3833, 16.0280, 0.08101],
    3: [-0.5094, 15.5253, 0.07969],
    4: [-0.6355, 15.2073, 0.07963],
    5: [-0.8534, 15.0957, 0.08019],
    6: [-1.3793, 15.2278, 0.08271],
    7: [-1.7606, 15.4562, 0.08600],
    8: [-2.0247, 15.8252, 0.09017],
    9: [-2.2107, 16.3186, 0.09418],
    10: [-2.2980, 16.9076, 0.09714],
    11: [-2.2726, 17.5509, 0.09918],
    12: [-2.1577, 18.1952, 0.10003],
    13: [-1.9899, 18.7945, 0.09999],
    14: [-1.8321, 19.2974, 0.09999],
    15: [-1.7052, 19.6956, 0.09984],
    16: [-1.6167, 19.9748, 0.09953],
    17: [-1.5768, 20.1515, 0.09938],
    18: [-1.6004, 20.2212, 0.09958],
  }
};

const PAED_BP_REF = {
  'M': {
    1: [85, 98, 102, 40, 52, 54],
    2: [87, 101, 105, 42, 54, 58],
    3: [88, 102, 105, 44, 56, 60],
    4: [89, 102, 106, 46, 58, 62],
    5: [90, 103, 107, 48, 60, 63],
    6: [91, 104, 108, 50, 62, 65],
    7: [92, 105, 109, 52, 64, 67],
    8: [94, 107, 111, 54, 66, 69],
    9: [95, 109, 113, 55, 67, 70],
    10: [97, 111, 115, 57, 68, 72],
    11: [99, 113, 117, 58, 70, 74],
    12: [101, 115, 119, 59, 72, 75],
    13: [104, 117, 121, 60, 73, 76],
    14: [106, 120, 124, 60, 73, 76],
    15: [109, 122, 126, 61, 74, 77],
    16: [111, 125, 129, 63, 75, 78],
    17: [114, 127, 131, 65, 77, 80],
  },
  'F': {
    1: [84, 97, 101, 41, 53, 57],
    2: [85, 98, 102, 43, 56, 59],
    3: [86, 100, 104, 44, 57, 61],
    4: [88, 101, 105, 46, 59, 62],
    5: [89, 102, 106, 48, 61, 64],
    6: [91, 104, 108, 50, 62, 65],
    7: [93, 106, 110, 52, 63, 66],
    8: [95, 108, 112, 53, 65, 68],
    9: [96, 110, 114, 55, 67, 70],
    10: [98, 112, 116, 56, 68, 71],
    11: [100, 114, 118, 57, 69, 72],
    12: [102, 116, 120, 58, 71, 74],
    13: [104, 117, 121, 60, 72, 75],
    14: [105, 118, 122, 61, 73, 76],
    15: [107, 120, 124, 62, 74, 77],
    16: [108, 121, 125, 63, 75, 78],
    17: [108, 122, 126, 64, 76, 79],
  }
};

function normCdf(z) {
  const t = 1.0 / (1.0 + 0.2316419 * Math.abs(z));
  const poly = t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  const p = 1.0 - 0.3989422803601 * Math.exp(-0.5 * z * z) * poly;
  return z >= 0 ? p : 1.0 - p;
}

let duplicateCheckTimeout = null;
export async function checkDuplicatePatient() {
  const alertEl = $('alert-duplicate-patient');
  const alertMsg = $('alert-duplicate-patient-msg');
  if (!alertEl) return;

  const name = ($('rev-name')?.value || '').trim();
  const phone = ($('rev-mobile')?.value || '').trim();
  const campId = state.activeRecord?.camp_id || state.selectedCampId || '';
  const currentRecordId = state.activeRecord?.id;

  if (!name || name.length < 3 || !campId) {
    alertEl.style.display = 'none';
    return;
  }

  clearTimeout(duplicateCheckTimeout);
  duplicateCheckTimeout = setTimeout(async () => {
    try {
      const res = await api.checkDuplicate(campId, name, phone, currentRecordId);
      if (res && res.has_duplicate && res.existing_record) {
        alertEl.style.display = 'block';
        const parentAlerts = $('review-clinical-alerts');
        if (parentAlerts) parentAlerts.style.display = 'flex';
        const ex = res.existing_record;
        const sourceTag = res.source === 'cloud' ? ' <span style="background:#FEF3C7;color:#92400E;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;">SYNCED ACROSS DEVICES</span>' : '';
        if (alertMsg) {
          alertMsg.innerHTML = `
            <b>Potential Duplicate:</b>${sourceTag} Patient <b>"${escapeHtml(ex.person_name)}"</b> (Record <code>${escapeHtml(ex.id)}</code>, ${escapeHtml(ex.gender || '')} ${ex.age ? `${escapeHtml(String(ex.age))}y` : ''}) was already scanned in this camp on ${ex.created_at ? ex.created_at.slice(0, 10) : 'today'}. Please verify this is not a duplicate intake.
          `;
        }
      } else {
        alertEl.style.display = 'none';
      }
    } catch (e) {
      console.warn('Duplicate check error:', e);
    }
  }, 350);
}

export function updateAssessmentVitalsSummary() {
  const h = $('rev-height')?.value.trim();
  const w = $('rev-weight')?.value.trim();
  const manualBmi = $('rev-bmi')?.value.trim();
  const bp = $('rev-bp')?.value.trim();
  const pulse = $('rev-pulse')?.value.trim();
  const atr = $('rev-atr')?.value.trim();
  const bmiText = $('rev-calculated-bmi')?.textContent?.trim();

  let bmi = '-- kg/m²';
  if (bmiText && bmiText !== '-- kg/m²' && !bmiText.includes('--')) {
    bmi = bmiText;
  } else if (manualBmi) {
    bmi = manualBmi.includes('kg/m') ? manualBmi : `${manualBmi} kg/m²`;
  } else {
    const hF = parseFloat(h);
    const wF = parseFloat(w);
    if (!isNaN(hF) && !isNaN(wF) && hF > 0 && wF > 0) {
      bmi = (wF / Math.pow(hF / 100, 2)).toFixed(1) + ' kg/m²';
    }
  }

  if ($('summary-vital-height')) $('summary-vital-height').textContent = h ? `${h} cm` : '-- cm';
  if ($('summary-vital-weight')) $('summary-vital-weight').textContent = w ? `${w} kg` : '-- kg';
  if ($('summary-vital-bmi')) $('summary-vital-bmi').textContent = bmi;
  if ($('summary-vital-bp')) $('summary-vital-bp').textContent = bp ? `${bp} mmHg` : '--/-- mmHg';
  if ($('summary-vital-pulse')) $('summary-vital-pulse').textContent = pulse ? `${pulse} bpm` : '-- bpm';
  if ($('summary-vital-atr')) $('summary-vital-atr').textContent = (atr !== '' && !isNaN(parseFloat(atr))) ? `${parseFloat(atr)}°` : '--°';

  const rawAge = $('rev-age')?.value.trim();
  const ageNum = rawAge ? parseFloat(rawAge) : null;
  const rawGender = ($('rev-gender')?.value || '').toUpperCase();
  const ctx = {
    isPaed: true,
    age: (!isNaN(ageNum) && ageNum > 0) ? ageNum : null,
    sexNorm: (rawGender.startsWith('F') || rawGender.startsWith('G')) ? 'F' : 'M',
    height: h ? parseFloat(h) : 0,
    weight: w ? parseFloat(w) : 0
  };
  const styleCard = (cardId, isAbn) => {
    const card = $(cardId);
    if (!card) return;
    card.style.background = isAbn ? '#FEF2F2' : '#fff';
    card.style.borderColor = isAbn ? '#FCA5A5' : '#DBEAFE';
  };
  const bmiNums = bmi.match(/[\d.]+/);
  styleCard('summary-card-bmi', bmiNums ? isFieldAbnormal('bmi', bmiNums[0], ctx) : false);
  styleCard('summary-card-bp', bp ? isFieldAbnormal('bp', bp, ctx) : false);
  styleCard('summary-card-atr', atr ? isFieldAbnormal('atr', atr, ctx) : false);
}

export function onVitalsChanged() {
  updateReviewClinicalAlerts();
  updateAssessmentVitalsSummary();
  evaluateAndApplyFieldHighlighting();
  checkDuplicatePatient();
}

export function isFieldAbnormal(fieldKey, value, ctx = {}) {
  if (value === null || value === undefined) return false;
  const valStr = String(value).replace(/^'+/, '').trim();
  if (!valStr) return false;
  const low = valStr.toLowerCase();

  const k = fieldKey.toLowerCase().replace(/^rev-/, '').replace(/^dyn-field-/, '');

  // Handle systemic normal/abnormal status columns first
  const sysStatusKeys = [
    'sys-rs', 'sys-cvs', 'sys-abdomen', 'sys-cns', 'sys-ent', 'sys-skin',
    'respiratory_system', 'cardiovascular_system', 'central_nervous_system',
    'musculoskeletal_system', 'others', 'psychological_consultation'
  ];
  if (['n (circled)', 'circled n'].includes(low)) return false;
  if (sysStatusKeys.includes(k)) {
    if (['abnormal', 'abn', 'defective'].includes(low)) return true;
    if (!ctx.isPaed && ['no', 'n'].includes(low)) return true;
    if (['yes', 'normal', 'nad', 'wnl', 'clear', 'intact', 'healthy', 'y', 'n', 'n (circled)', 'circled n'].includes(low)) return false;
  }

  if ([
    'none', 'nil', 'n/a', 'na', '-', '--', 'missing', 'unassessed', 'not assessed', 'not recorded',
    'absent', 'nad', 'wnl', 'normal', 'clear', 'intact', 'healthy', 'no', 'regular',
    'n', 'n (circled)', 'circled n', 'normal (nad)', 'no abnormality', 'no abnormalities',
    'given', 'given / positive', 'routine', 'routine hygiene', 'brush twice daily'
  ].includes(low)) {
    return false;
  }

  // 1. Blood Pressure
  if (k === 'bp' || k === 'blood_pressure' || k === 'blood_pressure_mmhg') {
    const parts = valStr.replace(/[^0-9/]/g, '').split('/');
    const sys = parseInt(parts[0], 10);
    const dia = parts[1] ? parseInt(parts[1], 10) : null;
    if (isNaN(sys)) return false;
    if (ctx.isPaed) {
      if (ctx.age === null || ctx.age === undefined || isNaN(ctx.age) || ctx.age < 0) return false;
      const ageInt = Math.min(17, Math.max(1, Math.round(ctx.age)));
      const bpRef = (typeof PAED_BP_REF !== 'undefined' ? PAED_BP_REF : {})[ctx.sexNorm || 'M']?.[ageInt];
      if (bpRef) {
        const [p50_sys, p90_sys, p95_sys, p50_dia, p90_dia, p95_dia] = bpRef;
        if (sys >= p90_sys || sys >= 120 || (dia && dia >= p90_dia)) return true;
      } else {
        if (sys >= 120 || (dia && dia >= 80)) return true;
      }
    } else {
      if (sys >= 130 || (dia && dia >= 80)) return true;
    }
    return false;
  }

  // 2. BMI
  if (k === 'calculated-bmi' || k === 'bmi' || k === 'body_mass_index') {
    const nums = valStr.match(/[\d.]+/);
    if (!nums) return false;
    const bmiVal = parseFloat(nums[0]);
    if (isNaN(bmiVal)) return false;
    if (ctx.isPaed) {
      if (ctx.age === null || ctx.age === undefined || isNaN(ctx.age) || ctx.age < 0) return false;
      if (ctx.age < 2.0 || ctx.age >= 18.0) return false;
      const ageInt = Math.round(ctx.age);
      const lms = (typeof IAP_LMS_BMI !== 'undefined' ? IAP_LMS_BMI : {})[ctx.sexNorm || 'M']?.[ageInt];
      if (lms && typeof normCdf === 'function') {
        const [L, M, S] = lms;
        let centile = 50;
        try {
          const z = (L === 0) ? (Math.log(bmiVal / M) / S) : (((Math.pow(bmiVal / M, L)) - 1.0) / (L * S));
          centile = normCdf(z) * 100.0;
        } catch (e) {
          centile = 50;
        }
        if (centile < 15.0 || centile >= 85.0) return true;
      } else {
        if (bmiVal < 14.0 || bmiVal >= 22.0) return true;
      }
    } else {
      if (bmiVal < 18.5 || bmiVal >= 23.0) return true;
    }
    return false;
  }

  // 3. Spinal Caliper ATR
  if (k === 'atr' || k === 'spinal_caliper_atr' || k === 'adams_forward_bend_test_atr' || k === 'atr_degrees') {
    const num = parseFloat(valStr);
    if (!isNaN(num) && num >= 5.0) return true;
    return false;
  }

  // 4. Pulse
  if (k === 'pulse' || k === 'pulse_bpm') {
    const pulseNum = parseInt(valStr, 10);
    if (isNaN(pulseNum)) return false;
    if (!ctx.isPaed) {
      if (pulseNum > 100 || pulseNum < 50) return true;
    }
    return false;
  }

  // 5. Random Blood Sugar
  if (k === 'rbs' || k === 'random_blood_sugar' || k === 'random_blood_sugar_mgdl') {
    const rbsNum = parseFloat(valStr);
    if (isNaN(rbsNum)) return false;
    if (rbsNum >= 140 || rbsNum < 70) return true;
    return false;
  }

  // 6. Waist Circumference
  if (k === 'waist' || k === 'waist_circumference_cm' || k === 'waist_cm') {
    const waistNum = parseFloat(valStr);
    if (isNaN(waistNum)) return false;
    const threshold = (ctx.sexNorm === 'F') ? 80 : 90;
    if (waistNum > threshold) return true;
    return false;
  }

  // 7. Allergies
  if (k === 'allergies' || k === 'known_allergies' || k === 'any_known_allergy') {
    if (['no known', 'nil', 'none', 'nad', 'no', 'na', 'no allergies', 'no known allergies', 'nil known', 'absent'].some(w => low === w || low.startsWith(w))) {
      return false;
    }
    return true;
  }

  // 8. Surgery / Hospitalization
  if (k === 'surgery' || k === 'previous_surgery_hospitalization') {
    if (['no', 'nil', 'none', 'nad', 'na', 'no surgery', 'no hospitalization', 'absent'].some(w => low === w)) {
      return false;
    }
    return true;
  }

  // 9. Current / Previous Medications
  if (k === 'medications' || k === 'current_previous_medications') {
    if (['no', 'nil', 'none', 'nad', 'na', 'no medications', 'none taken', 'absent'].some(w => low === w)) {
      return false;
    }
    return true;
  }

  // 10. Abdominal symptoms
  if (k === 'abdominal' || k === 'abdominal_pain_indigestion_constipation') {
    if (['no', 'nil', 'none', 'nad', 'na', 'absent', 'normal'].some(w => low === w)) {
      return false;
    }
    return true;
  }

  // 11. Irregular / PCOD / Menopause
  if (k === 'irregular_pcod_menopause' || k.includes('pcod') || k.includes('menopause')) {
    if (['no', 'nil', 'none', 'nad', 'na', 'regular', 'normal', 'absent'].some(w => low === w)) {
      return false;
    }
    if (['yes', 'irregular', 'pcod', 'pcos', 'menopause', 'positive', 'amenorrhea', 'dysmenorrhea'].some(w => low.includes(w))) {
      return true;
    }
    return false;
  }

  // 12. General Signs (Pallor, Icterus, Cyanosis, Edema, Clubbing, Lymphadenopathy, Deformity)
  if (['pallor', 'icterus', 'cyanosis', 'edema', 'clubbing', 'lymph', 'lymphadenopathy', 'deformity'].includes(k)) {
    if (['absent', 'nad', 'no', 'nil', 'none', 'na', 'normal', 'wnl', 'absent (nad)'].some(w => low === w || low.startsWith(w))) {
      return false;
    }
    return true;
  }

  // 12b. Vital Signs & Gait status / details
  if (['vital-signs-status', 'vital_signs_status', 'gait-status', 'gait_status'].includes(k)) {
    if (['normal', 'nad', 'wnl', 'stable', 'unremarkable', 'nil', 'none', 'na'].includes(low)) return false;
    return true;
  }
  if (['vital-signs-details', 'vital_signs_details', 'gait-details', 'gait_details'].includes(k)) {
    if (['none', 'nil', 'no', 'normal', 'nad', 'wnl', 'na', 'unremarkable'].includes(low)) return false;
    return true;
  }

  // 12c. Vaccination History & Paediatric Medical History concerns
  if (['vaccinated', 'vaccinated_for_age', 'immunization_status'].includes(k)) {
    if (['no', 'incomplete', 'partial', 'pending', 'not vaccinated', 'overdue', 'missed', 'due'].some(w => low === w || low.includes(w))) {
      return true;
    }
    return false;
  }
  if (['behaviour', 'behaviour_concerns', 'other-medical', 'other_medical_issues'].includes(k)) {
    if (['no', 'nil', 'none', 'normal', 'nad', 'wnl', 'absent', 'na', 'unremarkable'].includes(low)) return false;
    return true;
  }
  if (['doctor-advice', 'doctor_advice'].includes(k)) {
    if (['none', 'nil', 'no', 'normal', 'nad', 'na', 'routine', 'routine care'].includes(low)) return false;
    if (['refer', 'opd', 'follow up', 'follow-up', 'glasses', 'spectacles', 'caries', 'treatment', 'consult', 'eval', 'ent', 'ortho', 'dental'].some(w => low.includes(w))) {
      return true;
    }
    return false;
  }

  // 13. Systemic Exam details
  if (['sys-rs', 'sys-cvs', 'sys-abdomen', 'sys-cns', 'sys-ent', 'sys-skin', 'sys-hair', 'respiratory_system', 'cardiovascular_system', 'central_nervous_system', 'ear', 'nose', 'throat', 'skin', 'hair', 'musculoskeletal_system', 'otoscope_right_ear', 'otoscope_left_ear', 'sys_nose', 'sys_throat', 'sys_skin', 'sys_hair', 'sys_other_systems', 'ent', 'abdomen', 'cns', 'sys_abdomen', 'sys_cns', 'ent-rear', 'ent-lear', 'ent-nose', 'ent-throat'].includes(k)) {
    const lowCleaned = low
      .replace(/\b(no(?:\s+active)?|without|absent|nil)\s+(?:[a-z]+\s+){0,2}(lesions?|rash|eczema|scabies|dermatitis|pityriasis|discharge|polyp|congestion|infection|tonsill\w*|wax|impaction|perforation|murmur[s]?|wheeze|rhonchi|crepitation[s]?|creps|tender\w*|organomegaly|hepatomegaly|splenomegaly|mass|abnormal\w*|lice|nits|alopecia|dandruff)\b/g, '')
      .replace(/\b(non-?tender|not\s+tender|no\s+added\s+sounds?)\b/g, '');
    const normalPhrases = ['normal', 'nad', 'wnl', 'clear', 'intact', 'unremarkable', 'nil', 'none', 'healthy', 'patent', 'tm intact', 'intact tm', 's1s2 heard', 'no abnormality', 'no abnormalities', 'vesicular', 'soft, non-tender', 'soft non-tender', 'soft', 'conscious, oriented', 'conscious oriented', 'conscious', 'oriented', 'not recorded', 'n (circled)', 'circled n'];
    const abnPhrases = ['wax', 'csom', 'aom', 'dull', 'retracted', 'perforation', 'discharge', 'abnormal', 'congestion', 'infection', 'impaction', 'cerumen', 'fluid', 'dns', 'deviated', 'polyp', 'rhinitis', 'obstruction', 'tonsill', 'pharyng', 'erythem', 'exudat', 'inflam', 'swollen', 'pityriasis', 'eczema', 'scabies', 'rash', 'lesion', 'hypopigmented', 'dermatitis', 'pediculosis', 'lice', 'nits', 'alopecia', 'dandruff', 'murmur', 'wheeze', 'rhonchi', 'crepitation', 'creps', 'hepatomegaly', 'splenomegaly', 'mass', 'tender', 'organomegaly'];
    if (normalPhrases.some(n => low === n || low.startsWith(n) || lowCleaned.includes(n))) {
      if (!abnPhrases.some(a => lowCleaned.includes(a))) return false;
    }
    if (abnPhrases.some(a => lowCleaned.includes(a))) return true;
    if (!normalPhrases.some(n => low.includes(n))) return true;
    return false;
  }

  // 14. Vision
  if (['va-right', 'va-left', 'vision_distant_right', 'vision_distant_left', 'distant_vision_right', 'distant_vision_left'].includes(k)) {
    const cleaned = valStr.toUpperCase().replace(/\s+/g, '');
    if (['6/6', '6/5', '6/6UNAIDED', '6/6AIDED', '6/6WITHGLASSES'].includes(cleaned)) return false;
    if (['6/9', '6/12', '6/18', '6/24', '6/36', '6/60', 'CF', 'HM', 'PL', 'DEFECTIVE', 'REDUCED'].some(v => cleaned.startsWith(v) || cleaned.includes(v))) {
      return true;
    }
    return false;
  }

  // 15. Dental
  if (['dental-status', 'dental_status'].includes(k)) {
    if (['normal', 'nad', 'wnl', 'healthy'].includes(low)) return false;
    if (['abnormal', 'caries', 'defective', 'cavity', 'cavities', 'stains', 'calculus', 'gingivitis', 'plaque', 'malocclusion', 'fluorosis', 'crowding'].some(w => low.includes(w))) return true;
    return true;
  }
  if (['dental-abnormality', 'dental_abnormality'].includes(k)) {
    if (['none', 'nil', 'no', 'na', 'healthy', 'nad', 'normal'].includes(low)) return false;
    return true;
  }
  if (['dental-advice', 'dental_advice'].includes(k)) {
    if (['none', 'nil', 'no', 'routine hygiene', 'brush twice daily', 'routine', 'healthy', 'nad', 'normal'].includes(low)) return false;
    if (['refer', 'dentist', 'filling', 'extraction', 'scaling', 'consult', 'opd', 'treatment', 'ortho', 'caries', 'cavity', 'cavities', 'malocclusion', 'fluorosis', 'gingivitis', 'tartar', 'calculus', 'stains', 'crowding'].some(w => low.includes(w))) {
      return true;
    }
    return false;
  }

  // 16. Referral
  if (['referral', 'specialist_referred_to'].includes(k)) {
    if (['none', 'nil', 'no', 'no referral', 'not required', 'na', ''].includes(low)) return false;
    return true;
  }

  // 17. Family History
  if (k.startsWith('fam-') || k.startsWith('family_')) {
    if (['no', 'nil', 'none', 'nad', 'na', 'absent', 'negative'].includes(low)) return false;
    return true;
  }

  // 18. ECG / ECHO
  if (k === 'ecg' || k === 'echo' || k === 'ecg_notes' || k === 'echo_notes') {
    if (['normal', 'nad', 'wnl', 'unremarkable', 'nil', 'none', 'na', 'absent'].some(w => low === w || low.startsWith(w))) {
      return false;
    }
    return true;
  }

  return false;
}

export function evaluateAndApplyFieldHighlighting(record = null) {
  const rec = record || state.activeRecord || {};
  const rawAge = $('rev-age') ? $('rev-age').value.trim() : (rec.age !== undefined && rec.age !== null ? String(rec.age).trim() : '');
  const rawDob = $('rev-dob') ? $('rev-dob').value.trim() : (rec.dob || '');
  const rawExam = $('rev-exam-date') ? $('rev-exam-date').value.trim() : (rec.exam_date || rec.examination_date || '');

  let ageVal = null;
  if (rawAge) {
    const parsedAge = parseFloat(rawAge);
    if (!isNaN(parsedAge) && parsedAge >= 0) ageVal = parsedAge;
  }
  if (ageVal === null && rawDob && rawExam) {
    const ageRes = calculateCompletedAge(rawDob, rawExam);
    if (ageRes.age !== null) ageVal = ageRes.age;
  }

  const rawGender = ($('rev-gender') ? $('rev-gender').value.trim() : (rec.gender || '')).toUpperCase();
  const sexNorm = (rawGender.startsWith('F') || rawGender.startsWith('G') || rawGender.startsWith('W')) ? 'F' : 'M';
  const isPaed = true; // Every screening record in Ink 2 Insight is school health screening

  const rawHeight = $('rev-height') ? $('rev-height').value.trim() : (rec.height !== undefined && rec.height !== null ? String(rec.height).trim() : '');
  const heightVal = rawHeight ? parseFloat(rawHeight) : 0;

  const rawWeight = $('rev-weight') ? $('rev-weight').value.trim() : (rec.weight !== undefined && rec.weight !== null ? String(rec.weight).trim() : '');
  const weightVal = rawWeight ? parseFloat(rawWeight) : 0;

  let calculatedBmi = null;
  if (heightVal > 30 && weightVal > 1) {
    calculatedBmi = parseFloat((weightVal / ((heightVal / 100) * (heightVal / 100))).toFixed(1));
  }
  const ctx = { isPaed, age: ageVal, sexNorm, height: heightVal, weight: weightVal, bmi: calculatedBmi, record: rec };

  // Static review inputs
  const staticFieldIds = [
    'rev-bmi', 'rev-bp', 'rev-pulse', 'rev-rbs', 'rev-waist', 'rev-atr',
    'rev-vital-signs-status', 'rev-vital-signs-details', 'rev-gait-status', 'rev-gait-details',
    'rev-allergies', 'rev-surgery', 'rev-medications', 'rev-vaccinated', 'rev-behaviour', 'rev-other-medical',
    'rev-abdominal', 'rev-ent', 'rev-activity', 'rev-social',
    'rev-fam-diabetes', 'rev-fam-hypertension', 'rev-fam-heart', 'rev-fam-thyroid', 'rev-fam-asthma', 'rev-fam-other',
    'rev-pallor', 'rev-icterus', 'rev-cyanosis', 'rev-edema', 'rev-clubbing', 'rev-lymph', 'rev-ecg', 'rev-echo',
    'rev-sys-rs', 'rev-sys-cvs', 'rev-sys-abdomen', 'rev-sys-cns', 'rev-sys-ent', 'rev-sys-skin', 'rev-sys-hair', 'rev-sys-others',
    'rev-ent-rear', 'rev-ent-lear', 'rev-ent-nose', 'rev-ent-throat',
    'rev-va-right', 'rev-va-left', 'rev-vision-category', 'rev-dental-status', 'rev-dental-abnormality', 'rev-dental-advice',
    'rev-doctor-advice', 'rev-referral'
  ];

  staticFieldIds.forEach(id => {
    const el = $(id);
    if (!el) return;
    const isAbn = isFieldAbnormal(id, el.value, ctx);
    if (isAbn) {
      el.classList.add('field-flagged-red');
    } else {
      el.classList.remove('field-flagged-red');
    }
  });

  // Keep paired Status & Detail fields highlighted together
  const syncPairHighlight = (statusId, detailId) => {
    const st = $(statusId);
    const dt = $(detailId);
    if (!st || !dt) return;
    const dtVal = (dt.value || '').trim();
    const stVal = (st.value || '').trim();
    if (st.classList.contains('field-flagged-red') && dtVal && !/^(none|nil|no|nad|normal|na)$/i.test(dtVal)) {
      dt.classList.add('field-flagged-red');
    }
    if (dt.classList.contains('field-flagged-red') && stVal) {
      st.classList.add('field-flagged-red');
    }
  };
  syncPairHighlight('rev-vital-signs-status', 'rev-vital-signs-details');
  syncPairHighlight('rev-gait-status', 'rev-gait-details');
  syncPairHighlight('rev-dental-status', 'rev-dental-abnormality');

  // BMI pill highlighting
  const bmiPill = $('rev-calculated-bmi');
  if (bmiPill) {
    const isBmiAbn = calculatedBmi !== null && isFieldAbnormal('calculated-bmi', String(calculatedBmi), ctx);
    if (isBmiAbn) {
      bmiPill.classList.add('field-flagged-red');
    } else {
      bmiPill.classList.remove('field-flagged-red');
    }
  }

  // Dynamic template inputs
  const dynInputs = document.querySelectorAll('#dynamic-review-content input, #dynamic-review-content select, #dynamic-review-content textarea');
  dynInputs.forEach(el => {
    if (!el.id || !el.id.startsWith('dyn-field-')) return;
    const key = el.id.replace('dyn-field-', '');
    const val = el.type === 'checkbox' ? (el.checked ? 'Yes' : 'No') : el.value;
    const isAbn = isFieldAbnormal(key, val, ctx);
    if (isAbn) {
      el.classList.add('field-flagged-red');
    } else {
      el.classList.remove('field-flagged-red');
    }
  });
}

export function attachReviewFieldEventListeners() {
  const reviewScreen = $('review');
  if (reviewScreen && !reviewScreen._highlightListenersAttached) {
    reviewScreen._highlightListenersAttached = true;
    const handler = (e) => {
      const target = e.target;
      if (target && (target.tagName === 'INPUT' || target.tagName === 'SELECT' || target.tagName === 'TEXTAREA')) {
        onVitalsChanged();
      }
    };
    reviewScreen.addEventListener('input', handler, true);
    reviewScreen.addEventListener('change', handler, true);
  }
}

export function updateReviewClinicalAlerts(record) {
  const alertsContainer = $('review-clinical-alerts');
  if (!alertsContainer) return;

  // Fall back to activeRecord if record is omitted (Task 1B)
  const rec = record || state.activeRecord || {};

  const rawHeight = $('rev-height') ? $('rev-height').value.trim() : (rec.height !== undefined && rec.height !== null ? String(rec.height).trim() : '');
  const heightVal = rawHeight ? parseFloat(rawHeight) : 0;

  const rawWeight = $('rev-weight') ? $('rev-weight').value.trim() : (rec.weight !== undefined && rec.weight !== null ? String(rec.weight).trim() : '');
  const weightVal = rawWeight ? parseFloat(rawWeight) : 0;

  const rawAge = $('rev-age') ? $('rev-age').value.trim() : (rec.age !== undefined && rec.age !== null ? String(rec.age).trim() : '');
  const rawDob = $('rev-dob') ? $('rev-dob').value.trim() : (rec.dob || '');
  const rawExamDate = $('rev-exam-date') ? $('rev-exam-date').value.trim() : (rec.exam_date || rec.examination_date || '');

  const rawBp = $('rev-bp') ? $('rev-bp').value.trim() : (rec.blood_pressure || '');
  const bpVal = rawBp || '';

  const rawGender = ($('rev-gender') ? $('rev-gender').value.trim() : (rec.gender || '')).toUpperCase();
  const sexNorm = (rawGender.startsWith('F') || rawGender.startsWith('G') || rawGender.startsWith('W')) ? 'F' : 'M';

  const rawAtr = $('rev-atr') ? $('rev-atr').value.trim() : (rec.spinal_caliper_atr !== undefined && rec.spinal_caliper_atr !== null ? String(rec.spinal_caliper_atr).trim() : (rec.atr !== undefined && rec.atr !== null ? String(rec.atr).trim() : (rec.structured_record?.paediatric_growth?.atr_degrees || '')));
  const atrVal = rawAtr ? parseFloat(rawAtr) : 0;

  // If user edited DOB or exam date or age, hide badge and mark verified
  if ($('rev-dob') && document.activeElement === $('rev-dob')) {
    rec._datesHumanVerified = true;
    if ($('badge-dob')) $('badge-dob').style.display = 'none';
  }
  if ($('rev-exam-date') && document.activeElement === $('rev-exam-date')) {
    rec._datesHumanVerified = true;
    if ($('badge-exam-date')) $('badge-exam-date').style.display = 'none';
  }
  if ($('rev-age') && document.activeElement === $('rev-age')) {
    if ($('badge-age')) $('badge-age').style.display = 'none';
  }

  // Parse dates and determine completed age
  const parsedDob = parseClinicalDate(rawDob);
  const parsedExam = parseClinicalDate(rawExamDate);
  const isDateAmbiguous = parsedDob.isAmbiguous || parsedExam.isAmbiguous;
  const isDateLowConfidence = (rec.uncertain_fields || []).some(k => ['dob', 'date_of_birth', 'exam_date', 'examination_date'].includes(k));

  let calcAgeVal = null;
  if (parsedDob.date) {
    const refDateForAge = parsedExam.date ? rawExamDate : new Date().toLocaleDateString('en-GB');
    const ageRes = calculateCompletedAge(rawDob, refDateForAge);
    if (ageRes.age !== null) {
      calcAgeVal = ageRes.age;
    }
  }
  if ($('rev-age')) {
    if (document.activeElement === $('rev-age')) {
      delete $('rev-age').dataset.autoCalculated;
    } else if (calcAgeVal !== null && (!rawAge || $('rev-age').dataset.autoCalculated === '1')) {
      $('rev-age').value = String(calcAgeVal);
      $('rev-age').dataset.autoCalculated = '1';
      if ($('rev-age-unknown-banner')) $('rev-age-unknown-banner').style.display = 'none';
    }
  }

  let ageVal = null;
  let hasAgeDiscrepancy = false;
  let ageDiscrepancyMsg = '';
  if (rawAge) {
    const explicitNum = parseFloat(rawAge);
    if (!isNaN(explicitNum) && explicitNum > 0) {
      ageVal = explicitNum;
      if (calcAgeVal !== null && Math.abs(explicitNum - calcAgeVal) >= 1.0) {
        hasAgeDiscrepancy = true;
        ageDiscrepancyMsg = `Demographic Discrepancy: Recorded age (${explicitNum}) differs from calculated age (${calcAgeVal}) from DOB & Exam Date.`;
      }
    }
  } else if (calcAgeVal !== null) {
    ageVal = calcAgeVal;
  }

  const isPaed = true; // Every screening record in Ink 2 Insight is school health screening

  // 1. Live BMI Calculation
  const bmiPill = $('rev-calculated-bmi');
  const alertBmi = $('alert-high-bmi');
  const bmiBadge = $('bmi-alert-badge');
  const bmiTitle = $('bmi-alert-title');
  const bmiDesc = $('bmi-alert-desc');
  const pediatricNote = $('bmi-pediatric-note');

  let calculatedBmi = null;
  if (heightVal > 30 && weightVal > 1) {
    const heightMeters = heightVal / 100;
    calculatedBmi = parseFloat((weightVal / (heightMeters * heightMeters)).toFixed(1));
    if ($('rev-bmi') && !$('rev-bmi').value.trim()) {
      $('rev-bmi').value = String(calculatedBmi);
    }
  } else if ($('rev-bmi') && $('rev-bmi').value.trim()) {
    const m = $('rev-bmi').value.trim().match(/[\d.]+/);
    if (m) {
      const parsedManualBmi = parseFloat(m[0]);
      if (!isNaN(parsedManualBmi) && parsedManualBmi > 5 && parsedManualBmi < 80) {
        calculatedBmi = parsedManualBmi;
      }
    }
  }

  if (calculatedBmi !== null && !isNaN(calculatedBmi)) {
    let cat = 'Normal';
    let pillColor = '#059669';
    let pillBg = '#ECFDF5';

    if (calculatedBmi < 18.5) {
      cat = 'Underweight';
      pillColor = '#D97706';
      pillBg = '#FFFBEB';
    } else if (calculatedBmi >= 30.0) {
      cat = 'Obese (WHO Cl. II/III)';
      pillColor = '#DC2626';
      pillBg = '#FEF2F2';
    } else if (calculatedBmi >= 25.0) {
      cat = 'Obese (Asian-Indian) / Overweight';
      pillColor = '#DC2626';
      pillBg = '#FEF2F2';
    } else if (calculatedBmi >= 23.0) {
      cat = 'Overweight (Asian-Indian)';
      pillColor = '#EA580C';
      pillBg = '#FFF7ED';
    }

    if (bmiPill) {
      bmiPill.textContent = `${calculatedBmi} kg/m² (${cat})`;
      bmiPill.style.color = pillColor;
      bmiPill.style.background = pillBg;
    }
  } else {
    if (bmiPill) {
      bmiPill.textContent = '-- kg/m²';
      bmiPill.style.color = '#0284C7';
      bmiPill.style.background = '#E0F2FE';
      bmiPill.classList.remove('field-flagged-red');
    }
  }

  // 2. PAEDIATRIC ENGINE vs ADULT ENGINE
  const paedGrowthCard = $('paediatric-growth-card');
  const alertPaediatric = $('alert-paediatric-screening');
  const paedAlertsDesc = $('paediatric-alerts-desc');
  const paedBadge = $('paediatric-alerts-badge');
  const dateWarningEl = $('paediatric-date-warning');
  let currentPaedAlerts = [];

  if (hasAgeDiscrepancy) {
    currentPaedAlerts.push(ageDiscrepancyMsg);
  }

  if (isPaed) {
    if (paedGrowthCard) paedGrowthCard.style.display = 'block';
    if (alertBmi) alertBmi.style.display = 'none';

    const centileBadge = $('paediatric-bmi-centile-badge');
    const nutCat = $('paediatric-nutrition-category');
    const prog = $('paediatric-centile-progress');
    const sub = $('paediatric-growth-subtitle');

    // Date Verification Banner
    const needsDateVerification = (isDateLowConfidence || isDateAmbiguous) && !rec._datesHumanVerified;
    if (dateWarningEl) {
      if (needsDateVerification && ageVal !== null) {
        dateWarningEl.style.display = 'block';
      } else {
        dateWarningEl.style.display = 'none';
      }
    }

    if (ageVal === null || isNaN(ageVal) || ageVal <= 0) {
      // Missing Age: DO NOT SILENTLY CLAMP TO 2!
      if (sub) sub.textContent = 'Age Required • Paediatric Profile Pending';
      if (centileBadge) centileBadge.textContent = '-- Centile';
      if (prog) prog.style.width = '0%';
      if (nutCat) {
        nutCat.textContent = 'Age Required';
        nutCat.style.color = '#D97706';
      }
      const stagePill = $('paediatric-bp-stage-pill');
      if (stagePill) {
        stagePill.textContent = 'Age Required';
        stagePill.style.background = '#FFFBEB';
        stagePill.style.color = '#D97706';
      }
      const threshEl = $('paediatric-bp-thresholds');
      if (threshEl) threshEl.textContent = '--/-- mmHg';
      const noteEl = $('paediatric-bp-clinical-note');
      if (noteEl) noteEl.textContent = 'Valid age or Date of Birth with Examination Date required.';

      state.lastPaediatricResult = {
        paediatric_calculated_bmi: calculatedBmi,
        paediatric_bmi_classification: null,
        paediatric_bp_classification: null
      };
    } else if (ageVal < 2.0) {
      // Under 2 years: outside 2-18 range
      if (sub) sub.textContent = `Age ${ageVal}y • Infant/Toddler Profile (IAP LMS curves apply to 2–18y)`;
      if (centileBadge) centileBadge.textContent = 'N/A (<2y)';
      if (prog) prog.style.width = '0%';
      if (nutCat) {
        nutCat.textContent = 'Age < 2y (Clinical Review)';
        nutCat.style.color = '#D97706';
      }
      const stagePill = $('paediatric-bp-stage-pill');
      if (stagePill) {
        stagePill.textContent = 'N/A (<1y)';
        stagePill.style.background = '#FFFBEB';
        stagePill.style.color = '#D97706';
      }
      state.lastPaediatricResult = {
        paediatric_calculated_bmi: calculatedBmi,
        paediatric_bmi_classification: {
          centile: null,
          category: 'Age < 2 (Specialist Review)',
          age_used: ageVal,
          sex_used: sexNorm
        },
        paediatric_bp_classification: null
      };
    } else if (ageVal >= 18.0) {
      if (sub) {
        sub.textContent = `Age ${Math.round(ageVal)}y • ${sexNorm === 'F' ? 'Girl' : 'Boy'} Growth Profile (Senior)`;
      }
      const ageInt = 18;
      const lms = IAP_LMS_BMI[sexNorm]?.[ageInt];
      if (calculatedBmi && lms) {
        const [L, M, S] = lms;
        let centile = 50;
        try {
          const z = (L === 0) ? (Math.log(calculatedBmi / M) / S) : (((Math.pow(calculatedBmi / M, L)) - 1.0) / (L * S));
          centile = normCdf(z) * 100.0;
        } catch (e) {
          centile = 50;
        }
        centile = Math.max(0.1, Math.min(99.9, centile));
        if (centileBadge) centileBadge.textContent = `${centile.toFixed(1)}th Centile`;
        if (prog) prog.style.width = `${centile.toFixed(1)}%`;
        let categoryName = 'Normal Growth';
        let catColor = '#16A34A';
        if (centile < 3.0) {
          categoryName = 'Severe Thinness (SAM)';
          catColor = '#DC2626';
        } else if (centile < 15.0) {
          categoryName = 'Thinness (MAM)';
          catColor = '#D97706';
        } else if (centile >= 95.0) {
          categoryName = 'Obesity (≥95th)';
          catColor = '#DC2626';
        } else if (centile >= 85.0) {
          categoryName = 'Overweight (85th–95th)';
          catColor = '#EA580C';
        }
        if (nutCat) {
          nutCat.textContent = categoryName;
          nutCat.style.color = catColor;
        }
      }
      const bpRefRow = PAED_BP_REF[sexNorm]?.[17];
      if (bpVal && bpRefRow) {
        const parts = bpVal.replace(/[^0-9/]/g, '').split('/');
        const sys = parseInt(parts[0], 10);
        const dia = parts[1] ? parseInt(parts[1], 10) : null;
        const [p50_sys, p90_sys, p95_sys, p50_dia, p90_dia, p95_dia] = bpRefRow;
        const threshEl = $('paediatric-bp-thresholds');
        if (threshEl) threshEl.textContent = `${p90_sys}/${p90_dia} (p90) • ${p95_sys}/${p95_dia} (p95)`;
        const stagePill = $('paediatric-bp-stage-pill');
        const noteEl = $('paediatric-bp-clinical-note');
        let stageName = 'Normal BP';
        let stageBg = '#ECFDF5';
        let stageColor = '#059669';
        let noteText = 'Within normal limits for age and height.';
        if (!isNaN(sys)) {
          if (sys >= p95_sys || (dia && dia >= p95_dia)) {
            stageName = 'Elevated BP / Stage 1';
            stageBg = '#FFF7ED';
            stageColor = '#EA580C';
            noteText = 'Elevated blood pressure for adolescent reference.';
          }
        }
        if (stagePill) {
          stagePill.textContent = stageName;
          stagePill.style.background = stageBg;
          stagePill.style.color = stageColor;
        }
        if (noteEl) noteEl.textContent = noteText;
      }
    } else {
      // Valid Paediatric Range: 2 <= age < 18
      if (sub) {
        sub.textContent = `Age ${Math.round(ageVal)}y • ${sexNorm === 'F' ? 'Girl' : 'Boy'} Growth Profile`;
      }
      const ageInt = Math.round(ageVal);
      const lms = IAP_LMS_BMI[sexNorm]?.[ageInt];

      if (calculatedBmi && lms) {
        const [L, M, S] = lms;
        let centile = 50;
        try {
          const z = (L === 0) ? (Math.log(calculatedBmi / M) / S) : (((Math.pow(calculatedBmi / M, L)) - 1.0) / (L * S));
          centile = normCdf(z) * 100.0;
        } catch (e) {
          centile = 50;
        }
        centile = Math.max(0.1, Math.min(99.9, centile));

        if (centileBadge) centileBadge.textContent = `${centile.toFixed(1)}th Centile`;
        if (prog) prog.style.width = `${centile.toFixed(1)}%`;

        let categoryName = 'Normal Growth';
        let catColor = '#16A34A';

        if (centile < 3.0) {
          categoryName = 'Severely Thin (SAM)';
          catColor = '#DC2626';
          if (!needsDateVerification) {
            currentPaedAlerts.push(`BMI Alert [CRITICAL]: Severely Thin (<3rd centile: ${centile.toFixed(1)}th, BMI ${calculatedBmi})`);
          }
        } else if (centile < 15.0) {
          categoryName = 'Moderately Thin (MAM)';
          catColor = '#D97706';
          if (!needsDateVerification) {
            currentPaedAlerts.push(`BMI Alert [HIGH]: Moderately Thin (3rd-14.9th centile: ${centile.toFixed(1)}th, BMI ${calculatedBmi})`);
          }
        } else if (centile < 85.0) {
          categoryName = 'Normal Weight';
          catColor = '#16A34A';
        } else if (centile < 95.0) {
          categoryName = 'Overweight';
          catColor = '#EA580C';
          if (!needsDateVerification) {
            currentPaedAlerts.push(`BMI Alert [ADVISORY]: Overweight (85th-94.9th centile: ${centile.toFixed(1)}th, BMI ${calculatedBmi})`);
          }
        } else {
          categoryName = 'Obese';
          catColor = '#DC2626';
          if (!needsDateVerification) {
            currentPaedAlerts.push(`BMI Alert [HIGH]: Obese (≥95th centile: ${centile.toFixed(1)}th, BMI ${calculatedBmi})`);
          }
        }

        if (needsDateVerification) {
          categoryName = `${categoryName} (Unverified Date)`;
          catColor = '#D97706';
        }

        if (nutCat) {
          nutCat.textContent = categoryName;
          nutCat.style.color = catColor;
        }

        state.lastPaediatricResult = {
          paediatric_calculated_bmi: calculatedBmi,
          paediatric_bmi_classification: {
            centile: parseFloat(centile.toFixed(1)),
            category: categoryName,
            age_used: ageInt,
            sex_used: sexNorm,
            is_definitive: !needsDateVerification
          }
        };
      } else {
        // Height or weight cleared
        if (centileBadge) centileBadge.textContent = '-- Centile';
        if (prog) prog.style.width = '0%';
        if (nutCat) {
          nutCat.textContent = calculatedBmi === null ? 'Awaiting Vitals' : 'Growth Calculation Unavailable';
          nutCat.style.color = '#64748B';
        }
        if (state.lastPaediatricResult) {
          state.lastPaediatricResult.paediatric_calculated_bmi = null;
          state.lastPaediatricResult.paediatric_bmi_classification = null;
        }
      }

      // B. Paediatric BP Staging
      const bpAgeInt = Math.min(17, Math.max(1, Math.round(ageVal)));
      const bpRefRow = PAED_BP_REF[sexNorm]?.[bpAgeInt];
      const alertBp = $('alert-hypertension');
      if (alertBp) alertBp.style.display = 'none';

      if (bpVal && bpRefRow) {
        const parts = bpVal.replace(/[^0-9/]/g, '').split('/');
        const sys = parseInt(parts[0], 10);
        const dia = parts[1] ? parseInt(parts[1], 10) : null;
        const [p50_sys, p90_sys, p95_sys, p50_dia, p90_dia, p95_dia] = bpRefRow;
        const p99_sys = p95_sys + 12;

        const threshEl = $('paediatric-bp-thresholds');
        if (threshEl) threshEl.textContent = `${p90_sys}/${p90_dia} (p90) • ${p95_sys}/${p95_dia} (p95)`;

        const stagePill = $('paediatric-bp-stage-pill');
        const noteEl = $('paediatric-bp-clinical-note');

        let stageName = 'Normal BP';
        let stageBg = '#ECFDF5';
        let stageColor = '#059669';
        let noteText = 'Within normal limits for age and height.';

        if (!isNaN(sys)) {
          if (sys > (p99_sys + 5) || (dia && dia > (p95_dia + 12 + 5))) {
            stageName = 'Stage 2 HTN';
            stageBg = '#FEF2F2';
            stageColor = '#DC2626';
            noteText = 'Exceeds 99th percentile + 5 mmHg. Urgent medical evaluation indicated.';
            if (!needsDateVerification) {
              currentPaedAlerts.push(`BP Alert [CRITICAL]: Stage 2 HTN (${sys}/${dia || '--'} mmHg exceeds p99+5 ref ${p99_sys + 5})`);
            }
          } else if (sys >= p95_sys || (dia && dia >= p95_dia)) {
            stageName = 'Stage 1 HTN';
            stageBg = '#FFF7ED';
            stageColor = '#EA580C';
            noteText = 'Exceeds 95th percentile. Paediatrician follow-up recommended.';
            if (!needsDateVerification) {
              currentPaedAlerts.push(`BP Alert [HIGH]: Stage 1 HTN (${sys}/${dia || '--'} mmHg exceeds p95 ref ${p95_sys}/${p95_dia})`);
            }
          } else if (sys >= p90_sys || sys >= 120 || (dia && dia >= p90_dia)) {
            stageName = 'Elevated BP';
            stageBg = '#FFFBEB';
            stageColor = '#D97706';
            noteText = 'Above 90th percentile for age. Lifestyle counseling indicated.';
            if (!needsDateVerification) {
              currentPaedAlerts.push(`BP Alert [ADVISORY]: Elevated BP (${sys}/${dia || '--'} mmHg above 90th percentile)`);
            }
          }
        }

        if (stagePill) {
          stagePill.textContent = stageName;
          stagePill.style.background = stageBg;
          stagePill.style.color = stageColor;
        }
        if (noteEl) noteEl.textContent = noteText;

        if (!state.lastPaediatricResult) state.lastPaediatricResult = {};
        state.lastPaediatricResult.paediatric_bp_classification = {
          stage: stageName,
          reference_p90_sys: p90_sys,
          reference_p95_sys: p95_sys
        };
      } else {
        const stagePill = $('paediatric-bp-stage-pill');
        if (stagePill) {
          stagePill.textContent = 'Normal BP';
          stagePill.style.background = '#ECFDF5';
          stagePill.style.color = '#059669';
        }
        const threshEl = $('paediatric-bp-thresholds');
        if (threshEl) threshEl.textContent = '--/-- mmHg';
        if (state.lastPaediatricResult) {
          state.lastPaediatricResult.paediatric_bp_classification = null;
        }
      }
    }

    // C. Adams Forward Bend Test (ATR) Scoliosis Screening
    const atrBadge = $('paediatric-atr-alert-badge');
    if (!isNaN(atrVal) && atrVal >= 5.0) {
      if (atrBadge) atrBadge.style.display = 'none';
      currentPaedAlerts.push(`Scoliosis Screen [ADVISORY]: ATR ${atrVal}° ≥ 5°`);
    } else if (atrBadge) {
      atrBadge.style.display = 'none';
    }

  } else {
    // Adult
    if (paedGrowthCard) paedGrowthCard.style.display = 'none';
    if (alertBmi) alertBmi.style.display = 'none';
    const alertBp = $('alert-hypertension');
    if (alertBp) alertBp.style.display = 'none';
  }

  // Suppress unused card banners
  const alertMissing = $('alert-missing-fields');
  if (alertMissing) alertMissing.style.display = 'none';
  const alertRedFlags = $('alert-red-flags');
  if (alertRedFlags) alertRedFlags.style.display = 'none';
  if (alertPaediatric) alertPaediatric.style.display = 'none';
  alertsContainer.style.display = 'none';

  // Apply highlighting
  evaluateAndApplyFieldHighlighting(record);
}

export function markPhysicalExamNormal() {
  const normGeneral = 'Absent (NAD)';
  if ($('rev-pallor')) $('rev-pallor').value = normGeneral;
  if ($('rev-icterus')) $('rev-icterus').value = normGeneral;
  if ($('rev-cyanosis')) $('rev-cyanosis').value = normGeneral;
  if ($('rev-edema')) $('rev-edema').value = normGeneral;
  if ($('rev-clubbing')) $('rev-clubbing').value = normGeneral;
  if ($('rev-lymph')) $('rev-lymph').value = normGeneral;

  if ($('rev-gait-status')) $('rev-gait-status').value = 'Normal';
  if ($('rev-sys-rs')) $('rev-sys-rs').value = 'Normal vesicular breath sounds, no added sounds (NAD)';
  if ($('rev-sys-cvs')) $('rev-sys-cvs').value = 'S1 S2 heard, normal rhythm, no murmurs (NAD)';
  if ($('rev-sys-abdomen')) $('rev-sys-abdomen').value = 'Normal';
  if ($('rev-sys-cns')) $('rev-sys-cns').value = 'Normal';
  if ($('rev-ent-rear')) $('rev-ent-rear').value = 'Normal (NAD)';
  if ($('rev-ent-lear')) $('rev-ent-lear').value = 'Normal (NAD)';
  if ($('rev-ent-nose')) $('rev-ent-nose').value = 'Normal (NAD)';
  if ($('rev-ent-throat')) $('rev-ent-throat').value = 'Normal (NAD)';
  if ($('rev-sys-ent')) $('rev-sys-ent').value = 'Normal (NAD)';
  if ($('rev-sys-skin')) $('rev-sys-skin').value = 'Normal, no active dermatological lesions (NAD)';
  if ($('rev-sys-hair')) $('rev-sys-hair').value = 'Normal (NAD)';
  if ($('rev-sys-others')) $('rev-sys-others').value = 'Normal (RS, CVS, Abdomen, CNS NAD)';

  toast('Systemic exam & general signs populated as Normal (NAD) ✨');
  onVitalsChanged();
}

export function buildFullStructuredReviewPayload() {
  const originalExtraction = (state.activeRecord && state.activeRecord.original_ai_extraction && Object.keys(state.activeRecord.original_ai_extraction).length > 0)
    ? JSON.parse(JSON.stringify(state.activeRecord.original_ai_extraction))
    : null;

  const base = (state.activeRecord && state.activeRecord.structured_record && Object.keys(state.activeRecord.structured_record).length > 0)
    ? JSON.parse(JSON.stringify(state.activeRecord.structured_record))
    : (originalExtraction ? JSON.parse(JSON.stringify(originalExtraction)) : {});

  if (window.USE_TEMPLATE_UI === 1 && state.activeRecord && state.activeRecord.template_id) {
    const dynInputs = document.querySelectorAll('#dynamic-review-content input, #dynamic-review-content select, #dynamic-review-content textarea');
    if (dynInputs.length > 0) {
      base.attributes = base.attributes || {};
      dynInputs.forEach(el => {
        if (el.id && el.id.startsWith('dyn-field-')) {
          const key = el.id.replace('dyn-field-', '');
          const val = el.type === 'checkbox' ? (el.checked ? 'Yes' : 'No') : el.value.trim();
          base.attributes[key] = val;
        }
      });
    }
  }

  // Safeguard: Prioritize physician edits from rendered DOM fields.
  // Explicitly cleared fields remain cleared ('').
  // Unrendered clinical fields in base are preserved without data loss.
  base.personal_information = base.personal_information || {};
  if ($('rev-consent-screening')) base.personal_information.consent_screening = $('rev-consent-screening').checked ? 'Yes' : 'No';
  if ($('rev-name')) base.personal_information.full_name = $('rev-name').value.trim();
  if ($('rev-age')) base.personal_information.age = $('rev-age').value.trim();
  if ($('rev-gender')) base.personal_information.gender = $('rev-gender').value.trim();
  if ($('rev-blood-group')) base.personal_information.blood_group = $('rev-blood-group').value.trim();
  if ($('rev-dob')) base.personal_information.dob = $('rev-dob').value.trim();
  if ($('rev-doc-id')) base.personal_information.doc_id = $('rev-doc-id').value.trim();
  if ($('rev-adm-id')) base.personal_information.admission_id = $('rev-adm-id').value.trim();
  if ($('dyn-field-class_and_section')) {
    base.personal_information.class_and_section = $('dyn-field-class_and_section').value.trim();
  } else if ($('rev-class-and-section')) {
    base.personal_information.class_and_section = $('rev-class-and-section').value.trim();
  }
  if ($('rev-school')) base.personal_information.school_college_name = $('rev-school').value.trim();
  if ($('rev-parent-name')) base.personal_information.parent_or_spouse = $('rev-parent-name').value.trim();
  if ($('rev-mobile')) base.personal_information.mobile_number = $('rev-mobile').value.trim();
  if ($('rev-email')) base.personal_information.email = $('rev-email').value.trim();
  if ($('rev-address')) base.personal_information.address = $('rev-address').value.trim();

  base.health_assessment = base.health_assessment || {};
  if ($('rev-exam-date')) base.health_assessment.exam_date = $('rev-exam-date').value.trim();
  if ($('rev-height')) base.health_assessment.height_cm = $('rev-height').value.trim();
  if ($('rev-weight')) base.health_assessment.weight_kg = $('rev-weight').value.trim();
  if ($('rev-bmi')) base.health_assessment.bmi = $('rev-bmi').value.trim();
  if ($('rev-bp')) base.health_assessment.blood_pressure_mmhg = $('rev-bp').value.trim();
  if ($('rev-pulse')) base.health_assessment.pulse_bpm = $('rev-pulse').value.trim();
  if ($('rev-rbs')) base.health_assessment.random_blood_sugar_mgdl = $('rev-rbs').value.trim();
  if ($('rev-waist')) base.health_assessment.waist_circumference_cm = $('rev-waist').value.trim();
  if ($('rev-vital-signs-status')) base.health_assessment.vital_signs_status = $('rev-vital-signs-status').value.trim();
  if ($('rev-vital-signs-details')) base.health_assessment.vital_signs_details = $('rev-vital-signs-details').value.trim();
  if ($('rev-gait-status')) base.health_assessment.gait_status = $('rev-gait-status').value.trim();
  if ($('rev-gait-details')) base.health_assessment.gait_details = $('rev-gait-details').value.trim();
  if ($('rev-pallor')) base.health_assessment.pallor = $('rev-pallor').value.trim();
  if ($('rev-icterus')) base.health_assessment.icterus = $('rev-icterus').value.trim();
  if ($('rev-cyanosis')) base.health_assessment.cyanosis = $('rev-cyanosis').value.trim();
  if ($('rev-edema')) base.health_assessment.edema = $('rev-edema').value.trim();
  if ($('rev-clubbing')) base.health_assessment.clubbing = $('rev-clubbing').value.trim();
  if ($('rev-lymph')) base.health_assessment.lymphadenopathy = $('rev-lymph').value.trim();
  if ($('rev-ecg')) base.health_assessment.ecg_notes = $('rev-ecg').value.trim();
  if ($('rev-echo')) base.health_assessment.echo_notes = $('rev-echo').value.trim();
  if ($('rev-atr')) {
    base.health_assessment.atr_degrees = $('rev-atr').value.trim();
    base.health_assessment.spinal_caliper_atr = $('rev-atr').value.trim();
  }

  base.medical_history = base.medical_history || {};
  if ($('rev-allergies')) base.medical_history.known_allergies = $('rev-allergies').value.trim();
  if ($('rev-surgery')) {
    base.medical_history.previous_surgery_hospitalization = $('rev-surgery').value.trim();
    base.medical_history.past_surgery = $('rev-surgery').value.trim();
  }
  if ($('rev-medications')) {
    base.medical_history.current_previous_medications = $('rev-medications').value.trim();
    base.medical_history.current_medication = $('rev-medications').value.trim();
  }
  if ($('rev-vaccinated')) base.medical_history.vaccinated_for_age = $('rev-vaccinated').value.trim();
  if ($('rev-behaviour')) base.medical_history.behaviour_concerns = $('rev-behaviour').value.trim();
  if ($('rev-other-medical')) base.medical_history.other_medical_issues = $('rev-other-medical').value.trim();
  if ($('rev-abdominal')) base.medical_history.abdominal_pain_indigestion_constipation = $('rev-abdominal').value.trim();
  if ($('rev-ent')) base.medical_history.skin_hair_ear_nose_problems = $('rev-ent').value.trim();
  if ($('rev-activity')) base.medical_history.physical_activity = $('rev-activity').value.trim();
  if ($('rev-social')) base.medical_history.social_history = $('rev-social').value.trim();

  base.family_history = base.family_history || {};
  if ($('rev-fam-adults')) base.family_history.family_adults_count = $('rev-fam-adults').value.trim();
  if ($('rev-fam-minors')) base.family_history.family_minors_count = $('rev-fam-minors').value.trim();
  if ($('rev-fam-total')) base.family_history.immediate_family_count = $('rev-fam-total').value.trim();
  if ($('rev-pediatrician')) base.family_history.pediatrician_name = $('rev-pediatrician').value.trim();
  if ($('rev-fam-diabetes')) base.family_history.diabetes = $('rev-fam-diabetes').value.trim();
  if ($('rev-fam-hypertension')) base.family_history.hypertension = $('rev-fam-hypertension').value.trim();
  if ($('rev-fam-heart')) base.family_history.heart_disease = $('rev-fam-heart').value.trim();
  if ($('rev-fam-thyroid')) base.family_history.thyroid = $('rev-fam-thyroid').value.trim();
  if ($('rev-fam-asthma')) base.family_history.asthma = $('rev-fam-asthma').value.trim();
  if ($('rev-fam-other')) base.family_history.other_conditions = $('rev-fam-other').value.trim();

  base.system_examination = base.system_examination || {};
  if ($('rev-gait-status')) base.system_examination.gait_status = $('rev-gait-status').value.trim();
  if ($('rev-gait-details')) base.system_examination.gait_details = $('rev-gait-details').value.trim();
  if ($('rev-sys-rs')) base.system_examination.respiratory_system = $('rev-sys-rs').value.trim();
  if ($('rev-sys-cvs')) base.system_examination.cardiovascular_system = $('rev-sys-cvs').value.trim();
  if ($('rev-sys-abdomen')) base.system_examination.abdomen = $('rev-sys-abdomen').value.trim();
  if ($('rev-sys-cns')) base.system_examination.central_nervous_system = $('rev-sys-cns').value.trim();
  if ($('rev-ent-rear')) base.system_examination.otoscope_right_ear = $('rev-ent-rear').value.trim();
  if ($('rev-ent-lear')) base.system_examination.otoscope_left_ear = $('rev-ent-lear').value.trim();
  if ($('rev-ent-nose')) base.system_examination.sys_nose = $('rev-ent-nose').value.trim();
  if ($('rev-ent-throat')) base.system_examination.sys_throat = $('rev-ent-throat').value.trim();
  if ($('rev-sys-ent')) {
    base.system_examination.ear = $('rev-sys-ent').value.trim();
    base.system_examination.ent = $('rev-sys-ent').value.trim();
  }
  if ($('rev-sys-skin')) {
    base.system_examination.skin = $('rev-sys-skin').value.trim();
    base.system_examination.sys_skin = $('rev-sys-skin').value.trim();
  }
  if ($('rev-sys-hair')) {
    base.system_examination.hair = $('rev-sys-hair').value.trim();
    base.system_examination.sys_hair = $('rev-sys-hair').value.trim();
  }
  if ($('rev-sys-others')) {
    base.system_examination.sys_other_systems = $('rev-sys-others').value.trim();
    base.system_examination.others = $('rev-sys-others').value.trim();
  }

  base.vision = base.vision || {};
  if ($('rev-va-right')) base.vision.distant_vision_right = $('rev-va-right').value.trim();
  if ($('rev-va-left')) base.vision.distant_vision_left = $('rev-va-left').value.trim();
  if ($('rev-vision-category')) base.vision.vision_category = $('rev-vision-category').value.trim();

  base.dental = base.dental || {};
  if ($('rev-dental-status')) base.dental.normal = $('rev-dental-status').value.trim();
  if ($('rev-dental-abnormality')) base.dental.abnormality = $('rev-dental-abnormality').value.trim();
  if ($('rev-dental-advice')) base.dental.advice = $('rev-dental-advice').value.trim();

  base.referral = base.referral || {};
  if ($('rev-doctor-advice')) base.referral.doctor_advice = $('rev-doctor-advice').value.trim();
  if ($('rev-referral')) base.referral.specialist_referred_to = $('rev-referral').value.trim();
  if ($('rev-doc-sign')) base.referral.doctor_signature_present = $('rev-doc-sign').value.trim();

  // Paediatric Growth & Screening fields
  const ageNum = parseFloat($('rev-age')?.value || '');
  if (!isNaN(ageNum) && ageNum < 18) {
    base.paediatric_growth = base.paediatric_growth || {};
    const catText = $('paediatric-nutrition-category')?.textContent?.trim();
    const bpStage = $('paediatric-bp-stage-pill')?.textContent?.trim();
    const atrVal = parseFloat($('rev-atr')?.value || '');

    if (state.lastPaediatricResult?.paediatric_bmi_classification) {
      base.paediatric_growth.bmi_centile = state.lastPaediatricResult.paediatric_bmi_classification.centile;
      base.paediatric_growth.bmi_classification = state.lastPaediatricResult.paediatric_bmi_classification.category;
    } else if (catText) {
      base.paediatric_growth.bmi_classification = catText;
    }
    if (state.lastPaediatricResult?.paediatric_bp_classification) {
      base.paediatric_growth.bp_percentile = state.lastPaediatricResult.paediatric_bp_classification.stage;
      base.paediatric_growth.bp_classification = state.lastPaediatricResult.paediatric_bp_classification.stage;
    } else if (bpStage) {
      base.paediatric_growth.bp_classification = bpStage;
    }
    if ($('rev-bmi') && $('rev-bmi').value.trim()) {
      base.paediatric_growth.bmi = $('rev-bmi').value.trim();
    }
    if (!isNaN(atrVal)) {
      base.paediatric_growth.atr_degrees = atrVal;
      base.paediatric_growth.spinal_caliper_atr = atrVal;
      base.health_assessment = base.health_assessment || {};
      base.health_assessment.atr_degrees = atrVal;
      base.health_assessment.spinal_caliper_atr = atrVal;
    }
  }

  return base;
}

export function showMissingConfirmationModal(blankList, onProceed) {
  const modal = $('modal-missing-confirm');
  const chipsContainer = $('missing-fields-chips');
  if (chipsContainer) {
    chipsContainer.innerHTML = blankList.map(f =>
      `<span style="background:#FEE2E2;color:#991B1B;padding:4px 10px;border-radius:12px;font-size:12px;font-weight:700;">${escapeHtml(f)}</span>`
    ).join('');
  }
  window._proceedMissingCallback = onProceed;
  if (modal) modal.style.display = 'flex';
}

export function closeMissingConfirmModal() {
  const modal = $('modal-missing-confirm');
  if (modal) modal.style.display = 'none';
  window._proceedMissingCallback = null;
}

export function confirmApproveDespiteMissing() {
  state.missingApprovedOverride = true;
  const cb = window._proceedMissingCallback;
  closeMissingConfirmModal();
  if (cb) {
    cb();
  } else {
    promptBillConfirmation();
  }
}


export function toggleReviewDocs() {
  const box = $('review-docs-box');
  if (box) {
    box.style.display = box.style.display === 'none' ? 'block' : 'none';
  }
}

export function switchReviewTab(tabKey) {
  const tabs = ['personal', 'medical', 'family', 'vitals', 'health', 'system', 'vision', 'referral'];
  tabs.forEach(k => {
    const btn = $(`rtab-${k}`);
    const sec = $(`rsec-${k}`);
    if (btn) btn.classList.toggle('active', k === tabKey);
    if (sec) sec.classList.toggle('active', k === tabKey);
  });

  // Requirement 3: Combine Section 3 (Health Assessment) and Section 4 (Systemic Examination)
  if (tabKey === 'health' || tabKey === 'system') {
    if ($('rsec-health')) $('rsec-health').classList.add('active');
    if ($('rsec-system')) $('rsec-system').classList.add('active');
    if ($('rtab-health')) $('rtab-health').classList.add('active');
    if (tabKey === 'system' && $('rsec-system')) {
      $('rsec-system').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }

  if (tabKey === 'referral') {
    setTimeout(() => initSignaturePad(), 50);
  }
}

export function promptBillConfirmation() {
  if (!state.activeRecord) return;

  const essentialFields = [
    { label: 'Patient Name', id: 'rev-name' },
    { label: 'Age', id: 'rev-age' },
    { label: 'Gender', id: 'rev-gender' },
    { label: 'Height', id: 'rev-height' },
    { label: 'Weight', id: 'rev-weight' },
    { label: 'Blood Pressure', id: 'rev-bp' },
    { label: 'Known Allergies', id: 'rev-allergies' }
  ];

  const blankEssentials = essentialFields
    .filter(f => !($(f.id)?.value.trim()))
    .map(f => f.label);

  if (blankEssentials.length > 0 && !state.missingApprovedOverride) {
    showMissingConfirmationModal(blankEssentials, () => {
      promptBillConfirmation();
    });
    return;
  }

  // Consent Gating check
  const consentChecked = $('rev-consent-screening')?.checked ?? true;
  if (!consentChecked) {
    toast('Approval refused: Patient or parental consent is required before clinical approval.', true);
    return;
  }

  // Populate Bill Confirmation Modal details
  const patNameEl = $('bill-confirm-patient-name');
  if (patNameEl) {
    patNameEl.textContent = $('rev-name')?.value.trim() || state.activeRecord.person_name || 'Patient';
  }
  const campNameEl = $('bill-confirm-camp-name');
  if (campNameEl) {
    const activeCamp = state.camps.find(c => c.id === (state.activeRecord.camp_id || state.selectedCampId));
    campNameEl.textContent = activeCamp?.name || 'Screening Camp';
  }
  const docEl = $('bill-confirm-doctor');
  if (docEl) {
    docEl.textContent = state.doctorName || 'Camp Admin';
  }

  const modal = $('modal-bill-confirm');
  if (modal) {
    modal.style.display = 'flex';
  }
}

export function closeBillConfirmModal() {
  const modal = $('modal-bill-confirm');
  if (modal) modal.style.display = 'none';
}

export async function executeBillAndProceedToExcel() {
  closeBillConfirmModal();
  await approveAndSaveRecord();
}

export async function approveAndSaveRecord() {
  if (!state.activeRecord) return;

  const essentialFields = [
    { label: 'Patient Name', id: 'rev-name' },
    { label: 'Age', id: 'rev-age' },
    { label: 'Gender', id: 'rev-gender' },
    { label: 'Height', id: 'rev-height' },
    { label: 'Weight', id: 'rev-weight' },
    { label: 'Blood Pressure', id: 'rev-bp' },
    { label: 'Known Allergies', id: 'rev-allergies' }
  ];

  const blankEssentials = essentialFields
    .filter(f => !($(f.id)?.value.trim()))
    .map(f => f.label);

  if (blankEssentials.length > 0 && !state.missingApprovedOverride) {
    showMissingConfirmationModal(blankEssentials, () => {
      approveAndSaveRecord();
    });
    return;
  }

  // Consent Gating check
  const consentChecked = $('rev-consent-screening')?.checked ?? true;
  if (!consentChecked) {
    toast('Approval refused: Patient or parental consent is required before clinical approval.', true);
    return;
  }

  // Reset override flag for next record
  state.missingApprovedOverride = false;

  const btn = $('approve-btn');
  if (btn) btn.disabled = true;

  try {
    const fullStructured = buildFullStructuredReviewPayload();

    const dynName = $('dyn-field-person_name')?.value?.trim();
    const dynAge = $('dyn-field-age')?.value?.trim();
    const dynGender = $('dyn-field-gender')?.value?.trim();
    const dynHeight = $('dyn-field-height_cm')?.value?.trim() || $('dyn-field-height')?.value?.trim();
    const dynWeight = $('dyn-field-weight_kg')?.value?.trim() || $('dyn-field-weight')?.value?.trim();
    const dynBP = $('dyn-field-blood_pressure_mmhg')?.value?.trim() || $('dyn-field-blood_pressure')?.value?.trim();
    const dynClassSec = $('dyn-field-class_and_section')?.value?.trim();

    const fieldVal = (id, dynVal, fallback = '') => {
      if (dynVal !== undefined && dynVal !== null && dynVal !== '') return dynVal;
      const el = $(id);
      return el ? el.value.trim() : (fallback ?? '');
    };
    const updates = {
      id: state.activeRecord.id,
      camp_id: state.activeRecord.camp_id || 'camp_default',
      community_id: state.activeRecord.community_id || undefined,
      person_name: fieldVal('rev-name', dynName, state.activeRecord.person_name),
      age: fieldVal('rev-age', dynAge, state.activeRecord.age),
      gender: fieldVal('rev-gender', dynGender, state.activeRecord.gender),
      height: fieldVal('rev-height', dynHeight, state.activeRecord.height),
      weight: fieldVal('rev-weight', dynWeight, state.activeRecord.weight),
      bmi: $('rev-bmi') ? $('rev-bmi').value.trim() : (state.activeRecord.bmi || ''),
      blood_pressure: fieldVal('rev-bp', dynBP, state.activeRecord.blood_pressure),
      pulse: $('rev-pulse') ? $('rev-pulse').value.trim() : (state.activeRecord.pulse || ''),
      waist_circumference: $('rev-waist') ? $('rev-waist').value.trim() : (state.activeRecord.waist_circumference || ''),
      spinal_caliper_atr: $('rev-atr') ? $('rev-atr').value.trim() : (state.activeRecord.spinal_caliper_atr || ''),
      exam_date: $('rev-exam-date') ? $('rev-exam-date').value.trim() : (state.activeRecord.exam_date || ''),
      vital_signs_status: $('rev-vital-signs-status') ? $('rev-vital-signs-status').value.trim() : (state.activeRecord.vital_signs_status || ''),
      vital_signs_details: $('rev-vital-signs-details') ? $('rev-vital-signs-details').value.trim() : (state.activeRecord.vital_signs_details || ''),
      gait_status: $('rev-gait-status') ? $('rev-gait-status').value.trim() : (state.activeRecord.gait_status || ''),
      gait_details: $('rev-gait-details') ? $('rev-gait-details').value.trim() : (state.activeRecord.gait_details || ''),
      vaccinated_for_age: $('rev-vaccinated') ? $('rev-vaccinated').value.trim() : (state.activeRecord.vaccinated_for_age || ''),
      immunization_status: $('rev-vaccinated') ? $('rev-vaccinated').value.trim() : (state.activeRecord.immunization_status || ''),
      current_medication: $('rev-medications') ? $('rev-medications').value.trim() : (state.activeRecord.current_medication || ''),
      known_allergies: $('rev-allergies') ? $('rev-allergies').value.trim() : (state.activeRecord.known_allergies || ''),
      family_adults_count: $('rev-fam-adults') ? $('rev-fam-adults').value.trim() : (state.activeRecord.family_adults_count || ''),
      family_minors_count: $('rev-fam-minors') ? $('rev-fam-minors').value.trim() : (state.activeRecord.family_minors_count || ''),
      dob: $('rev-dob') ? $('rev-dob').value.trim() : (state.activeRecord.dob || ''),
      blood_group: $('rev-blood-group') ? $('rev-blood-group').value.trim() : (state.activeRecord.blood_group || ''),
      class_and_section: dynClassSec || ($('rev-class-and-section') ? $('rev-class-and-section').value.trim() : (state.activeRecord.class_and_section || '')),
      otoscope_right_ear: $('rev-ent-rear') ? $('rev-ent-rear').value.trim() : (state.activeRecord.otoscope_right_ear || ''),
      otoscope_left_ear: $('rev-ent-lear') ? $('rev-ent-lear').value.trim() : (state.activeRecord.otoscope_left_ear || ''),
      sys_nose: $('rev-ent-nose') ? $('rev-ent-nose').value.trim() : (state.activeRecord.sys_nose || ''),
      sys_throat: $('rev-ent-throat') ? $('rev-ent-throat').value.trim() : (state.activeRecord.sys_throat || ''),
      sys_other_systems: $('rev-sys-others') ? $('rev-sys-others').value.trim() : (state.activeRecord.sys_other_systems || ''),
      dental_abnormality: $('rev-dental-abnormality') ? $('rev-dental-abnormality').value.trim() : (state.activeRecord.dental_abnormality || ''),
      examination_details: (state.activeRecord?.examination_details && !state.activeRecord.examination_details.startsWith('BMI:')) ? state.activeRecord.examination_details : (state.activeRecord?.examination_details || 'Clinical screening recorded.'),
      doctor_advice: $('rev-doctor-advice') ? $('rev-doctor-advice').value.trim() : (state.activeRecord.doctor_advice || ''),
      referral_details: $('rev-referral') ? $('rev-referral').value.trim() : (state.activeRecord.referral_details || ''),
      reviewer_notes: $('rev-doctor-notes')?.value.trim() || 'Verified and approved.',
      structured_record: fullStructured,
      uncertain_fields: [],
      unresolved_flags: [],
      consent_given: consentChecked ? 1 : 0
    };

    // Safeguard: Preserve original AI extraction separately
    if (state.activeRecord.original_ai_extraction && Object.keys(state.activeRecord.original_ai_extraction).length > 0) {
      updates.original_ai_extraction = state.activeRecord.original_ai_extraction;
    }

    const ageValNum = parseFloat(updates.age);
    if (!isNaN(ageValNum) && ageValNum < 18) {
      updates.is_paediatric = 1;
      updates.target_group = 'paediatric';
      if (state.lastPaediatricResult) {
        updates.bmi_centile = state.lastPaediatricResult.paediatric_bmi_classification?.centile;
        updates.bmi_classification = state.lastPaediatricResult.paediatric_bmi_classification?.category;
        updates.bp_percentile = state.lastPaediatricResult.paediatric_bp_classification?.stage;
        updates.bp_classification = state.lastPaediatricResult.paediatric_bp_classification?.stage;
      }
    }

    // 1. Review edits with full structured 7-tab updates
    await api.reviewRecord(state.activeRecord.id, updates, state.doctorName);
    // 2. Explicit approval action (checks no unresolved flags remain, bills quota, marks approved)
    await api.approveRecord(state.activeRecord.id, state.doctorName, updates);
    state.reviewDirty = false;
    await api.unlockRecord(state.activeRecord.id, state.doctorName).catch(() => { });

    const campId = state.activeRecord.camp_id || state.selectedCampId;
    const camp = state.camps.find(x => x.id === campId);
    const campName = camp ? camp.name : 'Health Camp';

    // Ensure active camp is preserved for the next scan
    if (campId) {
      state.selectedCampId = campId;
    }

    // Background cache refresh of records
    api.getRecords().then(fresh => {
      if (Array.isArray(fresh)) {
        state.records = fresh;
      } else if (fresh && fresh.records) {
        state.records = fresh.records;
      }
    }).catch(() => { });

    // Clear current record context
    state.activeRecord = null;
    state.lastPaediatricResult = null;

    toast(`✅ Approved! Ready to scan next form for ${campName}.`);

    // Return user directly to the scanner page for this camp
    await startScan();
  } catch (err) {
    toast('Approval failed: ' + err.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

export async function saveDraftReview() {
  if (!state.activeRecord) return;
  const btn = $('save-draft-btn');
  if (btn) btn.disabled = true;

  try {
    const fullStructured = buildFullStructuredReviewPayload();

    const dynName = $('dyn-field-person_name')?.value?.trim() || $('dyn-field-full_name')?.value?.trim();
    const dynAge = $('dyn-field-age')?.value?.trim();
    const dynGender = $('dyn-field-gender')?.value?.trim();
    const dynHeight = $('dyn-field-height_cm')?.value?.trim() || $('dyn-field-height')?.value?.trim();
    const dynWeight = $('dyn-field-weight_kg')?.value?.trim() || $('dyn-field-weight')?.value?.trim();
    const dynBP = $('dyn-field-blood_pressure_mmhg')?.value?.trim() || $('dyn-field-blood_pressure')?.value?.trim();
    const dynClassSec = $('dyn-field-class_and_section')?.value?.trim();

    const draftVal = (id, dynVal, fallback = '') => {
      if (dynVal !== undefined && dynVal !== null && dynVal !== '') return dynVal;
      const el = $(id);
      return el ? el.value.trim() : (fallback ?? '');
    };
    const updates = {
      id: state.activeRecord.id,
      camp_id: state.activeRecord.camp_id || 'camp_default',
      community_id: state.activeRecord.community_id || undefined,
      person_name: draftVal('rev-name', dynName, state.activeRecord.person_name),
      age: draftVal('rev-age', dynAge, state.activeRecord.age),
      gender: draftVal('rev-gender', dynGender, state.activeRecord.gender),
      height: draftVal('rev-height', dynHeight, state.activeRecord.height),
      weight: draftVal('rev-weight', dynWeight, state.activeRecord.weight),
      bmi: $('rev-bmi') ? $('rev-bmi').value.trim() : (state.activeRecord.bmi || ''),
      blood_pressure: draftVal('rev-bp', dynBP, state.activeRecord.blood_pressure),
      pulse: $('rev-pulse') ? $('rev-pulse').value.trim() : (state.activeRecord.pulse || ''),
      waist_circumference: $('rev-waist') ? $('rev-waist').value.trim() : (state.activeRecord.waist_circumference || ''),
      spinal_caliper_atr: $('rev-atr') ? $('rev-atr').value.trim() : (state.activeRecord.spinal_caliper_atr || ''),
      exam_date: $('rev-exam-date') ? $('rev-exam-date').value.trim() : (state.activeRecord.exam_date || ''),
      vital_signs_status: $('rev-vital-signs-status') ? $('rev-vital-signs-status').value.trim() : (state.activeRecord.vital_signs_status || ''),
      vital_signs_details: $('rev-vital-signs-details') ? $('rev-vital-signs-details').value.trim() : (state.activeRecord.vital_signs_details || ''),
      gait_status: $('rev-gait-status') ? $('rev-gait-status').value.trim() : (state.activeRecord.gait_status || ''),
      gait_details: $('rev-gait-details') ? $('rev-gait-details').value.trim() : (state.activeRecord.gait_details || ''),
      vaccinated_for_age: $('rev-vaccinated') ? $('rev-vaccinated').value.trim() : (state.activeRecord.vaccinated_for_age || ''),
      immunization_status: $('rev-vaccinated') ? $('rev-vaccinated').value.trim() : (state.activeRecord.immunization_status || ''),
      current_medication: $('rev-medications') ? $('rev-medications').value.trim() : (state.activeRecord.current_medication || ''),
      known_allergies: $('rev-allergies') ? $('rev-allergies').value.trim() : (state.activeRecord.known_allergies || ''),
      family_adults_count: $('rev-fam-adults') ? $('rev-fam-adults').value.trim() : (state.activeRecord.family_adults_count || ''),
      family_minors_count: $('rev-fam-minors') ? $('rev-fam-minors').value.trim() : (state.activeRecord.family_minors_count || ''),
      dob: $('rev-dob') ? $('rev-dob').value.trim() : (state.activeRecord.dob || ''),
      blood_group: $('rev-blood-group') ? $('rev-blood-group').value.trim() : (state.activeRecord.blood_group || ''),
      class_and_section: dynClassSec || ($('rev-class-and-section') ? $('rev-class-and-section').value.trim() : (state.activeRecord.class_and_section || '')),
      otoscope_right_ear: $('rev-ent-rear') ? $('rev-ent-rear').value.trim() : (state.activeRecord.otoscope_right_ear || ''),
      otoscope_left_ear: $('rev-ent-lear') ? $('rev-ent-lear').value.trim() : (state.activeRecord.otoscope_left_ear || ''),
      sys_nose: $('rev-ent-nose') ? $('rev-ent-nose').value.trim() : (state.activeRecord.sys_nose || ''),
      sys_throat: $('rev-ent-throat') ? $('rev-ent-throat').value.trim() : (state.activeRecord.sys_throat || ''),
      sys_other_systems: $('rev-sys-others') ? $('rev-sys-others').value.trim() : (state.activeRecord.sys_other_systems || ''),
      dental_abnormality: $('rev-dental-abnormality') ? $('rev-dental-abnormality').value.trim() : (state.activeRecord.dental_abnormality || ''),
      examination_details: (state.activeRecord?.examination_details && !state.activeRecord.examination_details.startsWith('BMI:')) ? state.activeRecord.examination_details : (state.activeRecord?.examination_details || 'Clinical screening recorded.'),
      doctor_advice: $('rev-doctor-advice') ? $('rev-doctor-advice').value.trim() : (state.activeRecord.doctor_advice || ''),
      referral_details: $('rev-referral') ? $('rev-referral').value.trim() : (state.activeRecord.referral_details || ''),
      reviewer_notes: $('rev-doctor-notes')?.value.trim() || 'Draft review saved.',
      structured_record: fullStructured,
      consent_given: ($('rev-consent-screening')?.checked ?? true) ? 1 : 0,
      status: 'needs_review'
    };

    // Safeguard: Preserve original AI extraction separately
    if (state.activeRecord.original_ai_extraction && Object.keys(state.activeRecord.original_ai_extraction).length > 0) {
      updates.original_ai_extraction = state.activeRecord.original_ai_extraction;
    }

    await api.reviewRecord(state.activeRecord.id, updates, state.doctorName);
    state.reviewDirty = false;
    await api.unlockRecord(state.activeRecord.id, state.doctorName).catch(() => { });
    toast('Draft review saved (record remains in To check).');
    go('records');
  } catch (err) {
    toast('Failed to save draft: ' + err.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==========================================================================
// 7. Patient Records Screen (Organized by Club / Organization)
// ==========================================================================

export async function renderRecords() {
  // Guard: Don't render records without authentication
  const authToken = localStorage.getItem('auth_token');
  if (!authToken) {
    console.warn('[renderRecords] No auth token found, redirecting to landing');
    go('landing');
    return;
  }
  applyRoleBasedUI();

  // Fast path: render cached state immediately to eliminate white flash/flicker
  const populateOrgSelect = () => {
    const orgSelect = $('records-org-filter');
    if (orgSelect) {
      const currentVal = state.selectedCampId || 'all';
      const isWorker = getCurrentUserRole() === 'worker';
      orgSelect.innerHTML = `
        <option value="all">🏢 All Camps & Organizations (${(state.records || []).length} records total)</option>
        ${(state.camps || []).map(c => {
          const count = isWorker
            ? (state.records || []).filter(r => r.camp_id === c.id).length
            : (c.total_scanned || 0);
          return `
          <option value="${c.id}" ${c.id === currentVal ? 'selected' : ''}>
            ${escapeHtml(c.name)} (${count} records filed)
          </option>`;
        }).join('')}
      `;
      if (currentVal && currentVal !== 'all') {
        orgSelect.value = currentVal;
      }
    }
  };

  if (state.records && state.records.length > 0) {
    populateOrgSelect();
    filterRecords();
  } else {
    const container = $('records-full-list');
    if (container && !container.innerHTML.trim()) {
      container.innerHTML = `
        <div style="padding:32px 16px;text-align:center;color:var(--mute);">
          <div style="display:inline-block;width:22px;height:22px;border:2.5px solid var(--line);border-top-color:var(--teal);border-radius:50%;animation:spin 0.8s linear infinite;margin-bottom:10px;"></div>
          <div style="font-size:13px;font-weight:600;">Loading patient records…</div>
        </div>
      `;
    }
  }

  try {
    const targetCampId = (state.selectedCampId && state.selectedCampId !== 'all') ? state.selectedCampId : null;
    const rawRecords = await api.getRecords(targetCampId, null, { limit: targetCampId ? 2000 : 1000 });
    const records = Array.isArray(rawRecords) ? rawRecords : (rawRecords?.records || rawRecords || []);
    if (targetCampId && Array.isArray(state.records) && state.records.length > 0) {
      const mergedMap = new Map(state.records.map(r => [r.id, r]));
      (Array.isArray(records) ? records : []).forEach(r => mergedMap.set(r.id, r));
      state.records = Array.from(mergedMap.values());
    } else {
      state.records = Array.isArray(records) ? records : [];
    }
    populateOrgSelect();
    filterRecords();
  } catch (err) {
    console.error('Error fetching records:', err);
  }
}

export async function onRecordsOrgChange() {
  const orgSelect = $('records-org-filter');
  const selectedOrg = orgSelect ? orgSelect.value : 'all';
  state.selectedCampId = selectedOrg !== 'all' ? selectedOrg : null;
  filterRecords();
  try {
    const targetCampId = state.selectedCampId || null;
    const rawRecords = await api.getRecords(targetCampId, null, { limit: targetCampId ? 2000 : 1000 });
    const fetched = Array.isArray(rawRecords) ? rawRecords : (rawRecords?.records || []);
    if (Array.isArray(fetched) && fetched.length > 0) {
      if (targetCampId) {
        const mergedMap = new Map((state.records || []).map(r => [r.id, r]));
        fetched.forEach(r => mergedMap.set(r.id, r));
        state.records = Array.from(mergedMap.values());
      } else {
        state.records = fetched;
      }
      filterRecords();
    }
  } catch (_) { }
}

export function downloadActiveOrgExcel() {
  const orgSelect = $('records-org-filter');
  const selectedOrg = orgSelect ? orgSelect.value : (state.selectedCampId || 'all');
  if (selectedOrg && selectedOrg !== 'all') {
    exportCampExcel(selectedOrg);
  } else {
    exportExcel();
  }
}

export function setRecordsFilter(filter) {
  state.recordsFilter = filter;
  ['rf-all', 'rf-warn', 'rf-ok', 'rf-highrisk'].forEach(id => {
    const el = $(id);
    if (el) el.classList.remove('active');
  });
  if (filter === 'all' && $('rf-all')) $('rf-all').classList.add('active');
  if (filter === 'needs_review' && $('rf-warn')) $('rf-warn').classList.add('active');
  if (filter === 'reviewed' && $('rf-ok')) $('rf-ok').classList.add('active');
  if (filter === 'high_risk' && $('rf-highrisk')) $('rf-highrisk').classList.add('active');
  filterRecords();
}

export function filterRecords() {
  const query = ($('records-search')?.value || '').toLowerCase().trim();
  const filter = state.recordsFilter;
  const orgSelect = $('records-org-filter');
  const selectedOrg = orgSelect ? orgSelect.value : (state.selectedCampId || 'all');
  const container = $('records-full-list');
  if (!container) return;

  const filtered = state.records.filter(r => {
    // Org filter
    if (selectedOrg !== 'all' && String(r.camp_id) !== String(selectedOrg)) return false;

    // Search query
    const nameMatch = (r.person_name || '').toLowerCase().includes(query) ||
      (r.camp_name || '').toLowerCase().includes(query) ||
      (r.id || '').toLowerCase().includes(query);
    if (!nameMatch) return false;

    // Status / Risk filter
    if (filter === 'needs_review' && r.status !== 'needs_review') return false;
    if (filter === 'reviewed' && r.status !== 'reviewed' && r.status !== 'approved') return false;
    if (filter === 'high_risk') {
      const h = parseFloat(r.height);
      const w = parseFloat(r.weight);
      const bmi = (h > 40 && w > 2) ? (w / ((h / 100) * (h / 100))) : null;
      const bp = (r.blood_pressure || '').split('/');
      const sys = bp[0] ? parseInt(bp[0], 10) : null;
      const dia = bp[1] ? parseInt(bp[1], 10) : null;
      const hasHighBmi = bmi !== null && bmi >= 25.0;        // Overweight / Obese
      const hasLowBmi  = bmi !== null && bmi < 18.5;         // Underweight — also clinical risk
      const hasHighBp = (sys !== null && sys >= 140) || (dia !== null && dia >= 90);
      const refStr = (r.referral_details || '').trim().toLowerCase();
      const hasReferral = Boolean(refStr.length > 0 && !['none', 'nil', 'na', 'normal', 'no', 'nad'].includes(refStr));
      if (!hasHighBmi && !hasLowBmi && !hasHighBp && !hasReferral) return false;
    }
    return true;
  });

  // Update org count and download button text
  const orgCountEl = $('records-org-count');
  if (orgCountEl) {
    orgCountEl.textContent = `${filtered.length} records filed`;
  }

  const orgDlBtn = $('records-org-download-btn') || $('records-top-excel-btn');
  if (orgDlBtn) {
    if (selectedOrg !== 'all') {
      const activeCamp = state.camps.find(c => c.id === selectedOrg);
      const shortName = activeCamp ? (activeCamp.name.length > 20 ? activeCamp.name.slice(0, 18) + '…' : activeCamp.name) : 'Club';
      orgDlBtn.innerHTML = `
        <svg viewBox="0 0 24 24" style="width:14px;height:14px;fill:currentColor;"><path d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z"/></svg>
        Download ${escapeHtml(shortName)} Excel (.xlsx)
      `;
      orgDlBtn.title = `Download complete Excel workbook for ${activeCamp ? activeCamp.name : 'this organization'}`;
    } else {
      orgDlBtn.innerHTML = `
        <svg viewBox="0 0 24 24" style="width:14px;height:14px;fill:currentColor;"><path d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z"/></svg>
        Download All Excel (.xlsx)
      `;
      orgDlBtn.title = "Download complete Excel workbook for all organizations";
    }
  }

  if (filtered.length === 0) {
    if (selectedOrg !== 'all') {
      const activeCamp = state.camps.find(c => c.id === selectedOrg);
      const orgName = activeCamp ? activeCamp.name : 'this organization';
      container.innerHTML = `
        <div style="padding:28px 16px;text-align:center;color:var(--mute);background:#fff;border-radius:16px;border:1.5px dashed var(--line);margin-top:8px;">
          <p style="font-weight:700;color:var(--ink);margin-bottom:6px;font-size:15px;">No records yet for ${escapeHtml(orgName)}</p>
          <p style="font-size:13px;color:var(--mute);margin-bottom:14px;">Scan documents directly into this camp or select another camp.</p>
          <button class="btn" style="width:auto;display:inline-block;padding:9px 18px;font-size:13px;" onclick="window.app.scanForCamp('${selectedOrg}')">
            📷 Scan First Document into ${escapeHtml(orgName)}
          </button>
        </div>
      `;
    } else {
      container.innerHTML = `
        <div style="padding:24px;text-align:center;color:var(--mute);">
          No records match your search filter.
        </div>
      `;
    }
    return;
  }

  const tagStyle = {
    approved: ['Approved', 'tag'],
    reviewed: ['Approved', 'tag'],
    needs_review: ['To check', 'tag w'],
    failed: ['Failed', 'tag err']
  };

  container.innerHTML = filtered.map(r => {
    const initials = (r.person_name || 'U').charAt(0).toUpperCase();
    const tagInfo = tagStyle[r.status] || ['Reading…', 'tag r'];
    const timeStr = formatRelativeTime(r.created_at);
    const vitalsStr = [r.blood_pressure, r.height, r.weight].filter(Boolean).join(' · ');

    return `
      <div class="rec" onclick="window.app.openReview('${r.id}')">
        <span class="a">${initials}</span>
        <div>
          <b>${escapeHtml(r.person_name || 'Unknown Patient')}</b>
          ${vitalsStr ? `<span style="font-size:12px;color:var(--mute);margin-left:6px;">(${escapeHtml(vitalsStr)})</span>` : ''}<br>
          <small>${escapeHtml(r.camp_name || 'Clinic Camp')} · ${timeStr}</small>
        </div>
        <span class="${tagInfo[1]}">${tagInfo[0]}</span>
      </div>
    `;
  }).join('');
}

// ==========================================================================
// 8. Comprehensive Excel Export (.xlsx) & Live Spreadsheet Preview
// ==========================================================================

async function triggerDownload(url, filename = 'clinic_records_all.xlsx') {
  try {
    let token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
    if (!token && typeof api !== 'undefined' && typeof api.refreshAuthSession === 'function') {
      token = (await api.refreshAuthSession()) || '';
    }
    if (!token) {
      toast('Authentication required to export records.', true);
      return;
    }

    let downloadUrl = url;
    try {
      const ticketRes = await fetch('/api/export/ticket', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${token}` }
      });
      if (ticketRes.ok) {
        const ticketData = await ticketRes.json();
        if (ticketData && ticketData.ticket) {
          const parsedUrl = new URL(url, window.location.origin);
          parsedUrl.searchParams.delete('token');
          parsedUrl.searchParams.set('ticket', ticketData.ticket);
          downloadUrl = `${parsedUrl.pathname}${parsedUrl.search}`;
        }
      }
    } catch (_) { }
    const directUrl = downloadUrl.includes('ticket=') || downloadUrl.includes('token=')
      ? downloadUrl
      : (downloadUrl + (downloadUrl.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(token));
    const absoluteDirectUrl = new URL(directUrl, window.location.origin).href;
    const isMobile = /Android|iPhone|iPad|iPod|webOS/i.test(navigator.userAgent);

    if (window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function') {
      // React Native WebView: delegate to native Linking/DownloadManager so .xlsx actually saves to device
      window.ReactNativeWebView.postMessage(JSON.stringify({
        type: 'DOWNLOAD_FILE',
        url: absoluteDirectUrl,
        filename
      }));
    } else if (isMobile) {
      // Mobile browser: Direct anchor navigation
      const a = document.createElement('a');
      a.href = directUrl;
      a.setAttribute('download', filename);
      a.target = '_blank';
      document.body.appendChild(a);
      a.click();
      setTimeout(() => a.remove(), 1000);
    } else {
      // Desktop browsers: Blob download via anchor
      const headers = { 'Authorization': `Bearer ${token}` };
      const res = await fetch(url, { headers });
      if (res.ok) {
        const blob = await res.blob();
        const blobUrl = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = blobUrl;
        link.setAttribute('download', filename);
        link.style.display = 'none';
        document.body.appendChild(link);
        link.click();
        setTimeout(() => {
          if (link.parentNode) link.parentNode.removeChild(link);
          URL.revokeObjectURL(blobUrl);
        }, 1500);
      } else {
        window.open(directUrl, '_blank');
      }
    }

    toast('📥 Spreadsheet download started!');
  } catch (err) {
    console.error('[Download] Failed to download export:', err);
    toast('Download failed. Tap Download button to retry.', true);
  }
}

let currentExcelSheet = 'records';
let excelSearchQuery = '';

export function exportExcel(campId = null, onlyReviewed = false) {
  const targetCampId = campId || null;
  const camp = targetCampId ? state.camps.find(x => x.id === targetCampId) : null;
  const formType = $('export-form-type-select')?.value || (camp && camp.target_group) || null;
  const rawName = camp ? camp.name : (formType ? `${formType.toUpperCase()}_Records` : 'All_Organizations');
  const safeName = rawName.replace(/[^a-zA-Z0-9_\-]/g, '_').replace(/_+/g, '_') || 'Health_Records';
  const filename = `${safeName}_Health_Records.xlsx`;

  // Navigate user to the interactive Excel Sheet Viewer (manual download only)
  go('export');

  // Update Ribbon Title
  const ribTitle = $('excel-ribbon-filename');
  if (ribTitle) ribTitle.textContent = `${filename} (Live In-App Viewer)`;

  // Show prominent confirmation banner with manual download button
  const banner = $('excel-download-banner');
  if (banner) {
    banner.style.display = 'block';
    banner.innerHTML = `
      <div style="display:flex;align-items:flex-start;gap:12px;">
        <span style="font-size:26px;line-height:1;">📊</span>
        <div style="flex:1;min-width:0;">
          <b style="color:var(--teal2);font-size:14.5px;display:block;margin-bottom:2px;word-break:break-word;">${escapeHtml(rawName)} Excel Spreadsheet Ready</b>
          <p style="font-size:12.5px;color:var(--ink);margin:0 0 10px 0;line-height:1.4;">
            File: <code style="background:#fff;padding:2px 6px;border-radius:4px;border:1px solid var(--teal);font-weight:700;word-break:break-all;overflow-wrap:anywhere;display:inline-block;max-width:100%;font-size:11.5px;">${escapeHtml(filename)}</code>
          </p>
          <button onclick="window.app.executeExport()" class="btn" style="background:#107c41;color:#fff;font-weight:700;display:inline-flex;align-items:center;gap:6px;padding:9px 16px;border-radius:8px;font-size:13px;box-shadow:0 2px 6px rgba(16,124,65,0.3);border:none;cursor:pointer;">
            ⬇ Download Excel (.xlsx)
          </button>
        </div>
      </div>
    `;
  }

  // Sync select if campId specified
  const sel = $('export-camp-select');
  if (sel && targetCampId) {
    sel.value = targetCampId;
  }
  renderExcelPreview(currentExcelSheet);
}

export function exportCampExcel(campId) {
  const camp = state.camps.find(x => x.id === campId);
  const rawName = camp ? camp.name : 'Organization';
  const safeName = rawName.replace(/[^a-zA-Z0-9_\-]/g, '_').replace(/_+/g, '_') || 'Organization';
  const filename = `${safeName}_Health_Records.xlsx`;

  go('export');

  const sel = $('export-camp-select');
  if (sel) sel.value = campId;

  const ribTitle = $('excel-ribbon-filename');
  if (ribTitle) ribTitle.textContent = `${filename} (Live In-App Viewer)`;

  const banner = $('excel-download-banner');
  if (banner) {
    banner.style.display = 'block';
    banner.innerHTML = `
      <div style="display:flex;align-items:flex-start;gap:12px;">
        <span style="font-size:26px;line-height:1;">📊</span>
        <div style="flex:1;min-width:0;">
          <b style="color:var(--teal2);font-size:14.5px;display:block;margin-bottom:2px;word-break:break-word;">${escapeHtml(rawName)} Excel Spreadsheet Ready</b>
          <p style="font-size:12.5px;color:var(--ink);margin:0 0 10px 0;line-height:1.4;">
            File: <code style="background:#fff;padding:2px 6px;border-radius:4px;border:1px solid var(--teal);font-weight:700;word-break:break-all;overflow-wrap:anywhere;display:inline-block;max-width:100%;font-size:11.5px;">${escapeHtml(filename)}</code>
          </p>
          <button onclick="window.app.executeExport()" class="btn" style="background:#107c41;color:#fff;font-weight:700;display:inline-flex;align-items:center;gap:6px;padding:9px 16px;border-radius:8px;font-size:13px;box-shadow:0 2px 6px rgba(16,124,65,0.3);border:none;cursor:pointer;">
            ⬇ Download Excel (.xlsx)
          </button>
        </div>
      </div>
    `;
  }
  renderExcelPreview('records');
}

export function exportAdultExcel(campId = null) {
  toast('Adult workflows are retired. Opening Paediatric Health Records.');
  return exportPaediatricExcel(campId);
}

export function exportPaediatricExcel(campId = null) {
  const targetCampId = campId || ($('export-camp-select')?.value || null);
  const camp = targetCampId ? state.camps.find(x => x.id === targetCampId) : null;
  const safeCampName = camp ? camp.name.replace(/[^a-zA-Z0-9_\-]/g, '_') : (targetCampId || 'all');
  const filename = `Paediatric_Health_Records_${safeCampName}.xlsx`;

  go('export');
  const ribTitle = $('excel-ribbon-filename');
  if (ribTitle) ribTitle.textContent = `${filename} (Live In-App Viewer)`;
  const fTypeSel = $('export-form-type-select');
  if (fTypeSel) fTypeSel.value = 'paediatric';

  const banner = $('excel-download-banner');
  if (banner) {
    banner.style.display = 'block';
    banner.innerHTML = `
      <div style="display:flex;align-items:flex-start;gap:12px;">
        <span style="font-size:26px;line-height:1;">📊</span>
        <div style="flex:1;min-width:0;">
          <b style="color:var(--teal2);font-size:14.5px;display:block;margin-bottom:2px;word-break:break-word;">Paediatric Excel Spreadsheet Ready</b>
          <p style="font-size:12.5px;color:var(--ink);margin:0 0 10px 0;line-height:1.4;">
            File: <code style="background:#fff;padding:2px 6px;border-radius:4px;border:1px solid var(--teal);font-weight:700;word-break:break-all;overflow-wrap:anywhere;display:inline-block;max-width:100%;font-size:11.5px;">${escapeHtml(filename)}</code>
          </p>
          <button onclick="window.app.executeExport()" class="btn" style="background:#107c41;color:#fff;font-weight:700;display:inline-flex;align-items:center;gap:6px;padding:9px 16px;border-radius:8px;font-size:13px;box-shadow:0 2px 6px rgba(16,124,65,0.3);border:none;cursor:pointer;">
            ⬇ Download Excel (.xlsx)
          </button>
        </div>
      </div>
    `;
  }
  renderExcelPreview(currentExcelSheet);
}

export function executeExport() {
  const campSelect = $('export-camp-select');
  const campId = (campSelect && campSelect.value) ? campSelect.value : null;
  const onlyReviewed = $('export-only-reviewed')?.checked || false;
  const formType = $('export-form-type-select')?.value || 'paediatric';
  const camp = campId ? state.camps.find(x => x.id === campId) : null;
  const rawName = camp ? camp.name : (formType ? `${formType.toUpperCase()}_Records` : 'All_Organizations');
  const safeName = rawName.replace(/[^a-zA-Z0-9_\-]/g, '_').replace(/_+/g, '_') || 'Health_Records';
  const url = formType === 'paediatric'
    ? api.getPaediatricExportUrl(campId, onlyReviewed)
    : api.getExportUrl(campId, onlyReviewed, 'xlsx', formType);
  const filename = `${safeName}_Health_Records.xlsx`;

  // Manual user action -> trigger download
  triggerDownload(url, filename);
}

export function toggleExcelFullscreen() {
  const win = $('excel-window-el');
  const btn = $('excel-fs-btn');
  if (!win) return;
  const isFs = win.classList.toggle('fullscreen');
  if (btn) {
    btn.textContent = isFs ? '✕ Minimize' : '⛶ Fullscreen';
  }
}

export function switchExcelSheetTab(sheetKey) {
  currentExcelSheet = sheetKey;
  const tRec = $('extab-records');
  const tAttr = $('extab-attributes');
  const tCmp = $('extab-camps');
  if (tRec) tRec.classList.toggle('active', sheetKey === 'records');
  if (tAttr) tAttr.classList.toggle('active', sheetKey === 'attributes');
  if (tCmp) tCmp.classList.toggle('active', sheetKey === 'camps');
  renderExcelPreview(sheetKey);
}

export function filterExcelPreview() {
  excelSearchQuery = ($('excel-search-input')?.value || '').trim().toLowerCase();
  renderExcelPreview(currentExcelSheet);
}

export function onExportFilterChanged() {
  const sel = $('export-camp-select');
  const campId = sel ? sel.value : '';
  const ribTitle = $('excel-ribbon-filename');
  if (ribTitle) {
    ribTitle.textContent = campId ? `clinic_records_${campId}.xlsx (Live Viewer)` : 'clinic_records_all.xlsx (Live Viewer)';
  }
  renderExcelPreview(currentExcelSheet);
}

export function showAllCampsInExcel() {
  const sel = $('export-camp-select');
  if (sel) sel.value = '';
  const fType = $('export-form-type-select');
  if (fType) fType.value = '';
  const onlyRev = $('export-only-reviewed');
  if (onlyRev) onlyRev.checked = false;
  excelSearchQuery = '';
  const sInput = $('excel-search-input');
  if (sInput) sInput.value = '';
  const ribTitle = $('excel-ribbon-filename');
  if (ribTitle) ribTitle.textContent = 'All_Clinical_Records.xlsx (Live In-App Viewer)';
  renderExcelPreview('records');
}

export async function renderExcelPreview(sheetName = currentExcelSheet) {
  const container = $('excel-grid-container');
  if (!container) return;

  const selCampId = $('export-camp-select')?.value || null;
  const selCampObj = selCampId ? state.camps.find(c => c.id === selCampId) : null;
  const explicitFormType = $('export-form-type-select')?.value || null;
  const activeFormType = explicitFormType
    || (selCampObj && selCampObj.target_group)
    || ((state.records || []).some(r => r.target_group === 'paediatric' || r.is_paediatric) ? 'paediatric' : 'adult');
  const onlyApproved = $('export-only-reviewed')?.checked || false;
  const campsCountEl = $('excel-camps-count');
  if (campsCountEl) campsCountEl.textContent = state.camps.length;

  // Fetch complete record set when cache is empty or potentially truncated
  if (!state.records || state.records.length === 0 || state.records.length < (state.stats?.total_scanned || 0) || !state._excelFullLoaded) {
    try {
      const fresh = await api.getRecords(null, { limit: 5000 });
      if (Array.isArray(fresh)) {
        state.records = fresh;
        state._excelFullLoaded = true;
      } else if (fresh && fresh.records) {
        state.records = fresh.records;
        state._excelFullLoaded = true;
      }
    } catch (_) { }
  }

  if (sheetName === 'attributes') {
    // ── Sheet 2: Form Structure & Attributes Dictionary ────────────────────
    container.innerHTML = `
      <div style="padding:24px;text-align:center;color:var(--mute);">
        <div style="font-size:24px;animation:spin 1s linear infinite;display:inline-block;">⏳</div>
        <p style="font-size:13px;margin-top:6px;">Loading ${activeFormType.toUpperCase()} form attributes &amp; clinical data dictionary…</p>
      </div>
    `;

    try {
      const resp = await api.getFormAttributes(activeFormType);
      const attrs = (resp && resp.attributes) ? resp.attributes : [];
      const attrCountEl = $('excel-attributes-count');
      if (attrCountEl) attrCountEl.textContent = attrs.length;

      if (!attrs.length) {
        container.innerHTML = `<div style="padding:30px;text-align:center;color:var(--mute);">No attributes found for ${escapeHtml(activeFormType)} form.</div>`;
        return;
      }

      const headers = ["Attribute Key", "Clinical Label", "Page", "Section", "Data Type", "Recorded By", "Required", "Excel Header", "Validation Rule"];
      let html = `<table class="excel-table"><thead><tr>`;
      html += `<th class="col-corner">#</th>`;
      headers.forEach((h, idx) => {
        const colLetter = String.fromCharCode(65 + (idx % 26));
        html += `<th>
          <div class="excel-th-box">
            <span class="excel-th-letter">${colLetter}</span>
            <span class="excel-th-title">${escapeHtml(h)}</span>
          </div>
        </th>`;
      });
      html += `</tr></thead><tbody>`;

      attrs.forEach((a, idx) => {
        html += `<tr>`;
        html += `<td class="row-num">${idx + 1}</td>`;
        html += `<td><code>${escapeHtml(a.key || '')}</code></td>`;
        html += `<td><b>${escapeHtml(a.label || '')}</b></td>`;
        html += `<td style="text-align:center;">P${a.page_number || 1}</td>`;
        html += `<td>${escapeHtml(a.section_title || '')}</td>`;
        html += `<td><span class="tag" style="font-size:10px;background:#F1F5F9;color:#334155;">${escapeHtml(a.type || '')}</span></td>`;
        html += `<td>${escapeHtml((a.writer || '').toUpperCase())}</td>`;
        html += `<td style="text-align:center;"><span class="tag ${a.required ? 'e' : ''}" style="font-size:10px;">${a.required ? 'Mandatory' : 'Optional'}</span></td>`;
        html += `<td>${escapeHtml(a.export_column || a.key || '')}</td>`;
        html += `<td><small style="color:var(--mute);">${escapeHtml(a.validation || 'None')}</small></td>`;
        html += `</tr>`;
      });

      html += `</tbody></table>`;
      container.innerHTML = html;
    } catch (e) {
      container.innerHTML = `<div style="padding:30px;text-align:center;color:var(--err);">Failed to load attributes: ${escapeHtml(e.message || String(e))}</div>`;
    }

  } else if (sheetName === 'records') {
    // ── Sheet 1: Clinical Records ──────────────────────────────────────────
    let list = state.records.slice();
    if (selCampId) {
      list = list.filter(r => r.camp_id === selCampId);
    }
    if (onlyApproved) {
      list = list.filter(r => r.status === 'reviewed' || r.status === 'approved');
    }
    if (activeFormType === 'paediatric') {
      list = list.filter(r => r.target_group === 'paediatric' || (selCampObj && selCampObj.target_group === 'paediatric') || r.is_paediatric);
    } else if (activeFormType === 'adult' && explicitFormType) {
      list = list.filter(r => r.target_group !== 'paediatric' && (!selCampObj || selCampObj.target_group !== 'paediatric'));
    }

    if (excelSearchQuery) {
      list = list.filter(r => {
        const pName = (r.person_name || '').toLowerCase();
        const rId = (r.id || '').toLowerCase();
        const cName = (r.camp_name || '').toLowerCase();
        const bp = (r.blood_pressure || '').toLowerCase();
        return pName.includes(excelSearchQuery) || rId.includes(excelSearchQuery) || cName.includes(excelSearchQuery) || bp.includes(excelSearchQuery);
      });
    }

    const recordsCountEl = $('excel-records-count');
    if (recordsCountEl) recordsCountEl.textContent = list.length;

    if (list.length === 0) {
      const total = (state.records || []).length;
      container.innerHTML = `
        <div style="padding:28px 16px;text-align:center;color:var(--mute);">
          <div style="font-size:32px;margin-bottom:8px;">📋</div>
          <b style="color:var(--text);font-size:14px;display:block;">No records match the current spreadsheet filter</b>
          <p style="font-size:12.5px;margin:6px 0 14px 0;">${total > 0 ? `Showing 0 filtered records out of ${total} total records in database.` : 'No clinical records recorded yet.'}</p>
          ${total > 0 ? `
          <button onclick="window.app.showAllCampsInExcel()" class="btn secondary sm" style="display:inline-flex;align-items:center;gap:6px;padding:8px 16px;font-size:12.5px;margin:0 auto;border-radius:8px;font-weight:600;">
            👁️ Show All Records (${total})
          </button>
          ` : `
          <button onclick="window.app.go('scan')" class="btn primary sm" style="display:inline-flex;align-items:center;gap:6px;padding:8px 16px;font-size:12.5px;margin:0 auto;border-radius:8px;font-weight:600;">
            📸 Scan New Form
          </button>
          `}
        </div>
      `;
      return;
    }

    const isPaediatric = activeFormType === 'paediatric';
    const headers = isPaediatric ? [
      "Record ID", "School / Camp", "Class & Sec", "Admission ID", "Student Name", "Status",
      "Age", "Gender", "Blood Group", "Parent / Contact", "Height (cm)", "Weight (kg)",
      "BMI", "BMI Centile", "Blood Pressure", "BP Centile", "Pulse", "ATR Caliper (°)",
      "Gait", "Otoscopy Right", "Otoscopy Left", "Nose", "Throat",
      "Vaccinated", "Current Meds", "Family Members", "Other Systems",
      "Vision OD", "Vision OS", "Dental Status", "Dental Abnormality",
      "Admin / Clinical Advice", "Referral Specialist", "Screening Alerts"
    ] : [
      "Record ID", "Camp Name", "Person Name", "Review Status", "Age", "Gender",
      "Blood Pressure", "Pulse", "Height", "Weight", "BMI", "RBS (mg/dL)", "Waist",
      "Known Allergies", "Surgery / Hospital", "Medications", "Social History",
      "Family Diabetes", "Family HTN", "RS Exam", "CVS Exam", "Vision Right",
      "Vision Left", "Dental Status", "Specialist Referral", "Reviewed By", "Date"
    ];

    let html = `<table class="excel-table"><thead><tr>`;
    html += `<th class="col-corner">#</th>`;
    headers.forEach((h, idx) => {
      const colLetter = idx < 26
        ? String.fromCharCode(65 + idx)
        : String.fromCharCode(64 + Math.floor(idx / 26)) + String.fromCharCode(65 + (idx % 26));
      html += `<th>
        <div class="excel-th-box">
          <span class="excel-th-letter">${colLetter}</span>
          <span class="excel-th-title">${escapeHtml(h)}</span>
        </div>
      </th>`;
    });
    html += `</tr></thead><tbody>`;

    list.forEach((r, rowIdx) => {
      let sr = r.structured_record || {};
      if (typeof sr === 'string') {
        try { sr = JSON.parse(sr); } catch { sr = {}; }
      }
      const p = sr.personal_information || {};
      const m = sr.medical_history || {};
      const f = sr.family_history || {};
      const h = sr.health_assessment || {};
      const s = sr.system_examination || {};
      const vis = sr.vision || sr.vision_assessment || {};
      const den = sr.dental || sr.dental_assessment || {};
      const ref = sr.referral || {};
      const paed = sr.paediatric_growth || {};
      const pscreen = sr.paediatric_screening || {};

      const getVal = (grp, key, fallback = '') => {
        if (!grp || !grp[key]) return fallback;
        const v = grp[key];
        if (typeof v === 'object' && v !== null) return v.value !== undefined && v.value !== null ? v.value : fallback;
        return v || fallback;
      };

      const hVal = getVal(h, 'height_cm', r.height || '');
      const wVal = getVal(h, 'weight_kg', r.weight || '');
      let bmi = '';
      try {
        const hm = parseFloat(String(hVal).replace(/[^\d.]/g, ''));
        const wm = parseFloat(String(wVal).replace(/[^\d.]/g, ''));
        if (hm > 0 && wm > 0) {
          const hMeters = hm > 30 ? hm / 100 : hm;
          bmi = (wm / (hMeters * hMeters)).toFixed(1);
        }
      } catch { }

      const getRichVal = (grp, key, fallback = '') => {
        if (!grp || !grp[key]) return fallback;
        const v = grp[key];
        if (typeof v === 'object' && v !== null) {
          const val = v.value !== undefined && v.value !== null ? String(v.value).trim() : '';
          const det = String(v.details || v.notes || v.relationship || '').trim();
          if (det && (!val || /^(abnormal|yes|present|other[s]?)$/i.test(val))) return det;
          if (val && det && !val.toLowerCase().includes(det.toLowerCase())) return `${val} — ${det}`;
          return val || det || fallback;
        }
        return String(v || fallback);
      };
      const recordAge = parseFloat(getVal(p, 'age', r.age !== undefined && r.age !== null ? r.age : ''));
      const recordSex = String(getVal(p, 'gender', r.gender || '')).toUpperCase().startsWith('F') ? 'F' : 'M';
      const rowCtx = {
        isPaed: isPaediatric || r.target_group === 'paediatric' || Boolean(r.is_paediatric),
        age: (!isNaN(recordAge) && recordAge >= 0) ? recordAge : null,
        sexNorm: recordSex,
        record: r
      };

      let rowVals = [];
      let rowAbnKeys = [];
      if (isPaediatric) {
        const atrVal = getVal(paed, 'atr_degrees', getVal(paed, 'spinal_caliper_atr', getVal(h, 'atr_degrees', r.spinal_caliper_atr || '')));
        const alerts = r.paediatric_alerts || pscreen.alerts || [];
        const alertsStr = Array.isArray(alerts) ? alerts.join(', ') : (alerts || 'None');
        const bmiDisplay = getVal(h, 'bmi', getVal(paed, 'bmi', r.bmi || bmi));
        const famAdults = getVal(f, 'family_adults_count', r.family_adults_count || '');
        const famMinors = getVal(f, 'family_minors_count', r.family_minors_count || '');
        let famTotal = getVal(f, 'immediate_family_count', r.immediate_family_count || '');
        if (!famTotal && (famAdults !== '' || famMinors !== '')) {
          famTotal = `${famAdults || '0'}A / ${famMinors || '0'}C`;
        }
        rowVals = [
          r.id,
          r.camp_name || 'School Camp',
          r.class_and_section || getVal(p, 'class_and_section', ''),
          r.admission_id || getVal(p, 'admission_id', ''),
          getVal(p, 'full_name', r.person_name || 'Student'),
          r.status === 'reviewed' || r.status === 'approved' ? 'Approved' : 'To check',
          getVal(p, 'age', r.age || ''),
          getVal(p, 'gender', r.gender || ''),
          getVal(p, 'blood_group', r.blood_group || ''),
          getVal(p, 'parent_or_spouse', r.parent_guardian_name || ''),
          hVal,
          wVal,
          bmiDisplay,
          getVal(paed, 'bmi_centile', r.bmi_centile || pscreen.bmi_centile || ''),
          getVal(h, 'blood_pressure_mmhg', r.blood_pressure || ''),
          getVal(paed, 'bp_percentile', r.bp_percentile || pscreen.bp_percentile || ''),
          getVal(h, 'pulse_bpm', r.pulse || ''),
          atrVal,
          getRichVal(h, 'gait_status', getRichVal(s, 'gait_status', r.gait_status || getVal(sr, 'gait_status', 'Normal'))),
          r.otoscopy_right || getRichVal(s, 'otoscope_right_ear', getVal(sr, 'otoscope_right_ear', 'Not Recorded')),
          r.otoscopy_left || getRichVal(s, 'otoscope_left_ear', getVal(sr, 'otoscope_left_ear', 'Not Recorded')),
          r.sys_nose || getRichVal(s, 'sys_nose', getRichVal(s, 'nose', getVal(sr, 'sys_nose', 'Not Recorded'))),
          r.sys_throat || getRichVal(s, 'sys_throat', getRichVal(s, 'throat', getVal(sr, 'sys_throat', 'Not Recorded'))),
          getRichVal(m, 'vaccinated_for_age', getRichVal(m, 'immunization_status', r.vaccinated_for_age || r.immunization_status || 'Not Recorded')),
          getRichVal(m, 'current_previous_medications', getRichVal(m, 'current_medication', r.current_medication || 'None')),
          famTotal,
          getVal(s, 'sys_other_systems', getVal(s, 'others', getVal(sr, 'sys_other_systems', r.sys_other_systems || 'NAD'))),
          getVal(vis, 'distant_vision_right', getVal(vis, 'right_eye', '6/6')),
          getVal(vis, 'distant_vision_left', getVal(vis, 'left_eye', '6/6')),
          getVal(den, 'normal', getVal(den, 'dental_status', 'Normal')),
          getVal(den, 'dental_abnormality', getVal(den, 'abnormality', r.dental_abnormality || r.dental_caries || 'None')),
          getVal(ref, 'doctor_advice', r.doctor_advice || getVal(sr, 'doctor_advice', 'None')),
          getVal(ref, 'specialist_referred_to', r.referral_details || 'None'),
          alertsStr
        ];
        rowAbnKeys = [
          null, null, null, null, null, null,
          null, null, null, null, null, null,
          'bmi', null, 'bp', null, null, 'atr',
          'gait_status', 'otoscope_right_ear', 'otoscope_left_ear', 'sys_nose', 'sys_throat',
          'vaccinated_for_age', 'medications', null, 'sys_other_systems',
          'distant_vision_right', 'distant_vision_left', 'dental_status', 'dental_abnormality',
          'doctor_advice', 'referral', null
        ];
      } else {
        rowVals = [
          r.id,
          r.camp_name || 'Camp',
          getVal(p, 'full_name', r.person_name || 'Patient'),
          r.status === 'reviewed' || r.status === 'approved' ? 'Approved' : 'To check',
          getVal(p, 'age', r.age || ''),
          getVal(p, 'gender', r.gender || ''),
          getVal(h, 'blood_pressure_mmhg', r.blood_pressure || ''),
          getVal(h, 'pulse_bpm', ''),
          hVal,
          wVal,
          bmi,
          getVal(h, 'random_blood_sugar_mgdl', ''),
          getVal(h, 'waist_circumference_cm', ''),
          getVal(m, 'known_allergies', 'None'),
          getVal(m, 'previous_surgery_hospitalization', 'None'),
          getVal(m, 'current_previous_medications', 'None'),
          getVal(m, 'social_history', 'None'),
          getVal(f, 'diabetes', 'No'),
          getVal(f, 'hypertension', 'No'),
          getVal(s, 'respiratory_system', r.examination_details || 'Normal'),
          getVal(s, 'cardiovascular_system', 'Normal'),
          getVal(vis, 'distant_vision_right', '6/6'),
          getVal(vis, 'distant_vision_left', '6/6'),
          getVal(den, 'normal', 'Normal'),
          getVal(ref, 'specialist_referred_to', r.referral_details || 'None'),
          r.reviewed_by || '',
          r.created_at ? r.created_at.substring(0, 10) : ''
        ];
      }

      html += `<tr>`;
      html += `<td class="row-num">${rowIdx + 1}</td>`;
      rowVals.forEach((val, cIdx) => {
        let cellContent = escapeHtml(String(val || ''));
        const statusIdx = isPaediatric ? 5 : 3;
        if (cIdx === statusIdx) {
          const isApp = val === 'Approved';
          cellContent = `<span class="tag ${isApp ? '' : 'w'}" style="font-size:10.5px;padding:2px 8px;">${cellContent}</span>`;
        }
        if (isPaediatric && cIdx === 17 && parseFloat(String(val)) >= 5) {
          cellContent = `<span class="tag e" style="font-size:10px;">ATR ${cellContent}°</span>`;
        }
        const abnKey = rowAbnKeys[cIdx];
        const isCellAbn = abnKey ? isFieldAbnormal(abnKey, val, rowCtx) : false;
        const cellStyle = isCellAbn ? ' style="background:#FEF2F2;color:#991B1B;font-weight:700;"' : '';
        html += `<td${cellStyle}>${cellContent}</td>`;
      });
      html += `</tr>`;
    });

    html += `</tbody></table>`;
    container.innerHTML = html;

  } else {
    // ── Sheet 3: Camps Summary Table ──────────────────────────────────────
    const campsCountEl = $('excel-camps-count');
    if (campsCountEl) campsCountEl.textContent = state.camps.length;

    let html = `<table class="excel-table"><thead><tr>`;
    html += `<th class="col-corner">#</th>`;
    const campHeaders = ["Camp ID", "Camp Name", "Target Group", "Date", "Target Quota", "Total Scanned", "To Check", "Reviewed", "Progress %", "Created At"];
    campHeaders.forEach((h, idx) => {
      const colLetter = String.fromCharCode(65 + (idx % 26));
      html += `<th>
        <div class="excel-th-box">
          <span class="excel-th-letter">${colLetter}</span>
          <span class="excel-th-title">${escapeHtml(h)}</span>
        </div>
      </th>`;
    });
    html += `</tr></thead><tbody>`;

    state.camps.forEach((c, idx) => {
      const isPaed = c.target_group === 'paediatric';
      html += `<tr>`;
      html += `<td class="row-num">${idx + 1}</td>`;
      html += `<td>${escapeHtml(c.id)}</td>`;
      html += `<td><b>${escapeHtml(c.name)}</b></td>`;
      html += `<td><span class="tag" style="font-size:10px;background:${isPaed ? '#E0F2FE;color:#0284C7' : '#FCE7F3;color:#BE185D'};">${isPaed ? 'Paediatric' : 'Adult'}</span></td>`;
      html += `<td>${escapeHtml(c.date_str || '')}</td>`;
      html += `<td>${c.expected_records || 100}</td>`;
      html += `<td>${c.total_scanned || 0}</td>`;
      html += `<td>${c.to_check || 0}</td>`;
      html += `<td>${c.reviewed || 0}</td>`;
      html += `<td>${_computeCampProgressPct(c)}%</td>`;
      html += `<td>${(c.created_at || '').substring(0, 10)}</td>`;
      html += `</tr>`;
    });

    html += `</tbody></table>`;
    container.innerHTML = html;
  }
}

function populateExportSelects() {
  const sel = $('export-camp-select');
  if (sel) {
    const curVal = sel.value;
    sel.innerHTML = `
      <option value="" ${!curVal ? 'selected' : ''}>All Health Camps (All Records)</option>
      ${state.camps.map(c => `<option value="${c.id}" ${curVal === c.id ? 'selected' : ''}>${escapeHtml(c.name)} (${c.total_scanned || 0} records)</option>`).join('')}
    `;
  }

  const container = $('export-camps-list');
  if (container) {
    container.innerHTML = state.camps.map(c => `
      <div class="camp" style="display:flex;justify-content:space-between;align-items:center;">
        <div>
          <b>${escapeHtml(c.name)}</b><br>
          <small>${c.total_scanned || 0} records · ${c.date_str}</small>
        </div>
        <div style="display:flex;gap:6px;">
          <button class="btn ghost" style="width:auto;padding:6px 10px;font-size:12px;" onclick="window.app.exportCampExcel('${c.id}')">
            View / Download
          </button>
        </div>
      </div>
    `).join('');
  }

  // Render the live spreadsheet preview
  renderExcelPreview(currentExcelSheet);
}

// ==========================================================================
// 9. Camp Creation Modal
// ==========================================================================

export function openNewCampModal() {
  const ov = $('ov');
  if (ov) {
    ov.classList.add('on');
    if ($('cn')) $('cn').value = '';
    if ($('ci')) $('ci').value = '120';
    if ($('cd')) $('cd').value = 'Today';
    if ($('cerr')) $('cerr').textContent = '';
  }
}

export function closeNewCampModal() {
  const ov = $('ov');
  if (ov) ov.classList.remove('on');
}

export async function saveNewCamp() {
  const name = $('cn')?.value.trim();
  const quota = parseInt($('ci')?.value, 10) || 100;
  const dateStr = $('cd')?.value.trim() || 'Today';
  const targetGroup = $('cg')?.value || 'paediatric';
  const err = $('cerr');

  if (!name) {
    if (err) err.textContent = 'Please enter a health camp name.';
    return;
  }
  if (quota <= 0) {
    if (err) err.textContent = 'Expected records quota must be at least 1.';
    return;
  }

  try {
    const created = await api.createCamp(name, quota, dateStr, 'Chennai Health Camp', targetGroup);
    closeNewCampModal();
    state.selectedCampId = created.id;
    await renderHome();
    toast(`Health camp "${created.name}" created!`);
  } catch (ex) {
    if (err) err.textContent = 'Failed to create camp: ' + ex.message;
  }
}

// ==========================================================================
// 10. Settings & Demo Controls
// ==========================================================================

export async function renderSettings() {
  try {
    const status = await api.getStatus();
    const activeRoleNow = getCurrentUserRole() || '';
    const isWorkerNow = activeRoleNow === 'worker';
    const doc = state.doctorName || localStorage.getItem('clinic_doctor_name') || (isWorkerNow ? 'Field Worker' : 'Camp Admin');
    const email = localStorage.getItem('clinic_doctor_email') || (isWorkerNow ? 'Joined via Camp Code' : '—');
    const initial = doc.replace(/^Dr\.?\s*/i, '').charAt(0) || (isWorkerNow ? 'W' : 'A');

    if ($('settings-doctor-name')) $('settings-doctor-name').textContent = doc;
    if ($('settings-doctor-email')) $('settings-doctor-email').textContent = isWorkerNow && email.endsWith('@worker.camp') ? 'Joined via Camp Code' : email;
    if ($('settings-doctor-av')) $('settings-doctor-av').textContent = initial.toUpperCase();
    if ($('settings-doctor-role')) {
      $('settings-doctor-role').textContent = isWorkerNow ? 'Field Worker' : (activeRoleNow === 'community_admin' ? 'Admin' : 'Member');
    }
    if (isWorkerNow) {
      if ($('settings-doctor-scans')) $('settings-doctor-scans').textContent = String((state.records || []).length);
      if ($('settings-doctor-camps')) $('settings-doctor-camps').textContent = String((state.camps || []).length);
      const wCamp = (state.camps || [])[0];
      if ($('settings-community-name')) $('settings-community-name').textContent = wCamp ? wCamp.name : 'No Camp Joined';
    }

    // Fetch Doctor Profile & Community Data from backend API (Admins / non-camp-code accounts)
    const workerUid = String(state.user?.id || state.user?.user_id || state.doctorProfile?.id || '');
    const isCampCodeWorker = isWorkerNow && (workerUid.startsWith('wrk_') || email.endsWith('@worker.camp'));
    if (!isCampCodeWorker) {
      try {
        const profile = await api.getDoctorProfile();
        if (profile) {
          state.doctorProfile = profile;
          const name = profile.full_name || doc;
          const pEmail = profile.email || email;
          const spec = profile.specialization || 'Camp Administrator';
          const commName = profile.community_name || 'Primary Healthcare Outreach';
          const pInitial = name.replace(/^Dr\.?\s*/i, '').charAt(0) || 'A';

          if ($('settings-doctor-name')) $('settings-doctor-name').textContent = name;
          if ($('settings-doctor-email')) $('settings-doctor-email').textContent = pEmail;
          if ($('settings-doctor-av')) $('settings-doctor-av').textContent = pInitial.toUpperCase();
          if ($('settings-doctor-spec')) $('settings-doctor-spec').textContent = spec;
          if ($('settings-community-name')) $('settings-community-name').textContent = commName;

          const activeRoleNow = getCurrentUserRole() || profile.community_role || '';
          if ($('settings-doctor-role')) {
            $('settings-doctor-role').textContent = activeRoleNow === 'worker' ? 'Field Worker' : (activeRoleNow === 'community_admin' ? 'Admin' : 'Member');
          }

          if ($('settings-doctor-scans')) $('settings-doctor-scans').textContent = (profile.total_scans || 0).toLocaleString();
          if ($('settings-doctor-reviews')) $('settings-doctor-reviews').textContent = (profile.total_reviews || 0).toLocaleString();
          if ($('settings-doctor-camps')) $('settings-doctor-camps').textContent = (profile.camps_count || 0).toLocaleString();

          if (profile.community_id) localStorage.setItem('clinic_community_id', profile.community_id);
          if (profile.community_code) localStorage.setItem('clinic_community_code', profile.community_code);
          if (commName) localStorage.setItem('clinic_community_name', commName);

          if ($('settings-hub-title')) $('settings-hub-title').textContent = commName;
          if ($('settings-hub-code-sub')) $('settings-hub-code-sub').textContent = `Workspace Code: ${profile.community_code || '—'}`;
          if ($('settings-team-sub')) $('settings-team-sub').textContent = `${(state.camps || []).length} active camp(s) · Generate codes & manage team`;
          if ($('comm-active-name')) $('comm-active-name').textContent = commName;
          if ($('comm-active-code')) $('comm-active-code').textContent = profile.community_code || '—';
          if ($('team-modal-hub-sub')) $('team-modal-hub-sub').textContent = `${commName} · Share camp codes & view workers`;

          if ($('home-doctor-name')) $('home-doctor-name').textContent = name;
          if ($('home-avatar')) {
            const dAv = $('home-avatar');
            const letterEl = dAv.querySelector('span:first-child');
            if (letterEl && !letterEl.classList.contains('avatar-status-dot')) {
              letterEl.textContent = pInitial.toUpperCase();
            } else {
              dAv.textContent = pInitial.toUpperCase();
            }
          }
        }
      } catch (pErr) {
        console.warn('Could not load doctor profile from API:', pErr);
      }
    }

    applyRoleBasedUI();

    if (status) {
      if ($('settings-ai-provider')) {
        $('settings-ai-provider').textContent = status.ai_provider || 'Vision AI (Active)';
      }
      if ($('settings-ai-status')) {
        $('settings-ai-status').textContent = status.ai_configured ? 'Active API' : 'Unconfigured';
        $('settings-ai-status').className = status.ai_configured ? 'tag ok' : 'tag w';
      }
      if ($('settings-supabase-status')) {
        $('settings-supabase-status').textContent = status.supabase_configured ? (status.supabase_available ? 'Connected' : 'Degraded') : 'Unconfigured';
        $('settings-supabase-status').className = (status.supabase_configured && status.supabase_available) ? 'tag ok' : 'tag w';
      }
    }

    if ((getCurrentUserRole() || '') === 'community_admin') {
      await refreshAdminBilling(true);
    }
  } catch (err) {
    console.error('Error in renderSettings:', err);
  }
}

export function renderAdminAiBillingCard(billing) {
  if (!billing || typeof billing !== 'object') return;
  const perScan = billing.per_scan || {};
  const totals = billing.totals || {};
  const pricing = billing.pricing || {};
  const fx = Number(billing.usd_inr || 97);
  const model = billing.model || 'claude-sonnet-5-5';

  if ($('ai-cost-model-line')) {
    const modeTag = perScan.is_measured ? 'Live Metered' : 'Telemetry Baseline';
    $('ai-cost-model-line').textContent = `${model} · ₹${fx}/USD · $${pricing.input_usd_per_1m ?? 3}/1M in · $${pricing.output_usd_per_1m ?? 15}/1M out (${modeTag})`;
  }
  if ($('ai-cost-per-scan-inr')) {
    $('ai-cost-per-scan-inr').textContent = `₹${Number(perScan.cost_inr || 0).toFixed(2)}`;
  }
  if ($('ai-cost-per-scan-tokens')) {
    const tIn = Number(perScan.tokens_in || 0).toLocaleString();
    const tOut = Number(perScan.tokens_out || 0).toLocaleString();
    const cachedTok = Number(perScan.cache_read_tokens || 0);
    const cacheTag = cachedTok > 0 ? ` · ${cachedTok.toLocaleString()} cached` : '';
    $('ai-cost-per-scan-tokens').textContent = `${tIn} in + ${tOut} out${cacheTag}`;
  }
  if ($('ai-cost-total-scans')) {
    $('ai-cost-total-scans').textContent = Number(totals.total_scans || billing.used_scans || 0).toLocaleString();
  }
  if ($('ai-cost-metered-badge')) {
    const m = Number(totals.metered_scans || 0);
    const u = Number(totals.unmetered_scans || 0);
    $('ai-cost-metered-badge').textContent = u > 0 ? `${m} metered · ${u} prior est.` : `${m} metered`;
  }
  if ($('ai-cost-total-inr')) {
    $('ai-cost-total-inr').textContent = `₹${Number(totals.cost_inr || billing.est_claude_cost_inr || 0).toFixed(2)}`;
  }
  if ($('ai-cost-total-usd')) {
    $('ai-cost-total-usd').textContent = `$${Number(totals.cost_usd || billing.est_claude_cost_usd || 0).toFixed(3)} USD`;
  }

  const whyEl = $('ai-cost-why-list');
  if (whyEl) {
    const reasons = Array.isArray(billing.why_this_cost) ? billing.why_this_cost : [];
    whyEl.innerHTML = reasons.length
      ? reasons.map(r => `<div>• ${escapeHtml(r)}</div>`).join('')
      : '<div>No breakdown available yet.</div>';
  }

  const whereEl = $('ai-cost-where-list');
  if (whereEl) {
    const rows = Array.isArray(billing.where_tokens_go) ? billing.where_tokens_go : [];
    whereEl.innerHTML = rows.map(item => {
      const tokStr = Number(item.total_tokens || 0).toLocaleString();
      const inrStr = Number(item.cost_inr || 0).toFixed(2);
      const callsStr = Number(item.calls || 0) > 0 ? `${item.calls} call${item.calls === 1 ? '' : 's'} · ` : '';
      const estTag = item.is_estimated ? ' (est.)' : '';
      return `
        <div style="border-bottom:1px solid #F1F5F9;padding-bottom:7px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <b style="color:#0F172A;font-size:12px;">${escapeHtml(item.title || '')}</b>
            <span style="white-space:nowrap;font-weight:800;color:${Number(item.cost_inr || 0) > 0 ? '#6D28D9' : '#059669'};">₹${inrStr}${estTag}</span>
          </div>
          <div style="color:#64748B;font-size:11px;margin-top:2px;">${callsStr}${tokStr} tokens — ${escapeHtml(item.reason || '')}</div>
        </div>
      `;
    }).join('');
  }

  const recentWrap = $('ai-cost-recent-wrap');
  const recentEl = $('ai-cost-recent-list');
  const recent = Array.isArray(billing.recent_scans) ? billing.recent_scans : [];
  if (recentWrap && recentEl) {
    if (recent.length > 0) {
      recentWrap.style.display = 'block';
      recentEl.innerHTML = recent.map(sc => {
        const label = sc.person_name || (sc.record_id ? `Record ${String(sc.record_id).slice(0, 8)}` : 'Scan');
        const tag = sc.is_retake ? ' · Retake' : (sc.retries > 0 ? ` · ${sc.retries} retry` : '');
        return `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 0;border-bottom:1px dashed #E2E8F0;">
            <div>
              <b style="color:#0F172A;">${escapeHtml(label)}</b>
              <span style="color:#64748B;"> (${Number(sc.tokens_in || 0).toLocaleString()} in + ${Number(sc.tokens_out || 0).toLocaleString()} out${tag})</span>
            </div>
            <b style="color:#6D28D9;white-space:nowrap;">₹${Number(sc.cost_inr || 0).toFixed(2)}</b>
          </div>
        `;
      }).join('');
    } else {
      recentWrap.style.display = 'none';
    }
  }
}

export async function refreshAdminBilling(silent = false) {
  const btn = $('ai-cost-refresh-btn');
  if (btn && !silent) {
    btn.disabled = true;
    btn.textContent = '…';
  }
  try {
    const billing = await api.getAdminBilling();
    renderAdminAiBillingCard(billing);
  } catch (err) {
    console.warn('Could not load admin AI billing summary:', err);
    if (!silent) {
      toast('Could not refresh AI cost breakdown: ' + err.message, true);
    }
  } finally {
    if (btn && !silent) {
      btn.disabled = false;
      btn.textContent = '↻ Refresh';
    }
  }
}

export async function clearClinicCache() {
  if (!confirm('Clear local database cache and refresh latest records from cloud?')) {
    return;
  }

  try {
    await api.clearAllData();
    await renderHome();
    toast('Local database cache cleared.');
    go('home');
  } catch (err) {
    toast('Failed to clear cache: ' + err.message, true);
  }
}

export async function resetDemoData() {
  return clearClinicCache();
}

// --------------------------------------------------------------------------
// Doctor Profile Management & Community Team Controls
// --------------------------------------------------------------------------

export function toggleEditDoctorProfile(show) {
  const box = $('settings-profile-edit-box');
  if (!box) return;
  const isVisible = box.style.display !== 'none';
  const targetState = show !== undefined ? show : !isVisible;
  box.style.display = targetState ? 'block' : 'none';

  if (targetState) {
    const profile = state.doctorProfile || {};
    if ($('settings-input-name')) $('settings-input-name').value = profile.full_name || $('settings-doctor-name')?.textContent || '';
    if ($('settings-input-spec')) $('settings-input-spec').value = profile.specialization || $('settings-doctor-spec')?.textContent || '';
  }
}

export async function saveDoctorProfile() {
  const nameInput = $('settings-input-name');
  const specInput = $('settings-input-spec');
  const full_name = nameInput ? nameInput.value.trim() : '';
  const specialization = specInput ? specInput.value.trim() : '';

  if (!full_name) {
    toast('Please enter a name', true);
    return;
  }

  try {
    const updated = await api.updateDoctorProfile({
      full_name,
      specialization
    });
    state.doctorName = (updated && updated.full_name) || full_name;
    if (state.doctorProfile) {
      state.doctorProfile.full_name = state.doctorName;
      state.doctorProfile.specialization = specialization || state.doctorProfile.specialization;
    }
    localStorage.setItem('clinic_doctor_name', state.doctorName);
    updateDoctorDisplays();
    toast('Admin profile updated successfully!');
    toggleEditDoctorProfile(false);
    await renderSettings();
  } catch (err) {
    toast('Failed to update profile: ' + (err.message || 'Error'), true);
  }
}

export async function openTeamManagementModal() {
  const modal = $('team-management-modal');
  if (modal) modal.style.display = 'flex';

  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
  const commName = state.doctorProfile?.community_name || localStorage.getItem('clinic_community_name') || 'Organization';
  if ($('team-modal-hub-sub')) $('team-modal-hub-sub').textContent = `${commName} · Share camp codes & view workers`;

  const commRole = state.activeCommunity?.role || state.doctorProfile?.community_role;
  const isAdmin = commRole === 'community_admin' || getCurrentUserRole() === 'community_admin';
  const pendingWrap = $('team-pending-memberships-wrap');
  if (pendingWrap) pendingWrap.style.display = 'none';

  // Render cached camp codes immediately while refreshing in background
  if (Array.isArray(state.camps) && state.camps.length > 0) {
    renderCampJoinCodesList();
  }

  await Promise.all([
    api.getCamps().then(c => { if (Array.isArray(c)) state.camps = c; }).catch(() => { }),
    isAdmin ? loadPendingMemberships() : Promise.resolve()
  ]);

  renderCampJoinCodesList();
  await loadTeamMembers();
}

export function renderCampJoinCodesList() {
  const listEl = $('team-camps-codes-list');
  const countEl = $('team-camps-count');
  if (!listEl) return;

  const camps = state.camps || [];
  if (countEl) countEl.textContent = camps.length;

  if (camps.length === 0) {
    listEl.innerHTML = `<div style="padding:16px;text-align:center;color:#64748B;font-size:12.5px;">No active camps yet. Tap + New Camp to create one.</div>`;
    return;
  }

  listEl.innerHTML = camps.map(c => {
    const code = c.camp_code || 'PENDING';
    const escId = escapeHtml(c.id).replace(/'/g, "\\'");
    const escCode = escapeHtml(code).replace(/'/g, "\\'");
    const scans = Number(c.total_scanned || 0);
    const target = Number(c.expected_records || 100);
    return `
        <div class="ios-row" style="cursor:default;padding:12px 14px;gap:10px;">
          <div class="ios-row-body">
            <span class="ios-row-title">${escapeHtml(c.name)}</span>
            <span class="ios-row-sub">
              <code style="font-weight:700;color:#0F172A;background:#F1F5F9;padding:1px 6px;border-radius:5px;letter-spacing:0.4px;">${escapeHtml(code)}</code>
              · ${scans}/${target} forms
            </span>
          </div>
          <button type="button" class="ios-chip-btn primary" onclick="window.app.copyTextValue('${escCode}', 'Camp Code')">
            Copy
          </button>
          <button type="button" class="ios-chip-btn" title="Generate new camp code" onclick="window.app.rotateCampJoinCode('${escId}')">
            ↻
          </button>
        </div>
      `;
  }).join('');
}

export async function rotateCampJoinCode(campId) {
  if (!campId) return;
  try {
    const res = await api.rotateCampCode(campId);
    const newCode = res?.camp_code || res?.camp?.camp_code;
    if (newCode && Array.isArray(state.camps)) {
      const idx = state.camps.findIndex(c => c.id === campId);
      if (idx >= 0) state.camps[idx] = { ...state.camps[idx], camp_code: newCode };
    }
    renderCampJoinCodesList();
    if (typeof renderCampsList === 'function') renderCampsList();
    toast(`New camp code: ${newCode}`);
  } catch (err) {
    toast(err?.data?.error || err.message || 'Could not regenerate camp code', true);
  }
}

export function closeTeamManagementModal() {
  const modal = $('team-management-modal');
  if (modal) modal.style.display = 'none';
  if (state.currentScreen === 'settings') {
    renderSettings().catch(() => { });
  }
}

export async function loadPendingMemberships() {
  const wrap = $('team-pending-memberships-wrap');
  const listEl = $('team-pending-list');
  const countEl = $('team-pending-count');
  if (!wrap || !listEl) return;

  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
  if (!commId) {
    wrap.style.display = 'none';
    return;
  }

  try {
    const res = await api.listPendingMemberships(commId);
    const pending = (res && res.pending_memberships) ? res.pending_memberships : (res && res.memberships ? res.memberships : []);
    if (countEl) countEl.textContent = pending.length;

    if (pending.length === 0) {
      wrap.style.display = 'none';
      return;
    }

    wrap.style.display = 'block';
    listEl.innerHTML = pending.map(m => {
      const u = m.user || {};
      const name = u.full_name || u.name || m.user_email || 'Applicant';
      const email = u.email || m.user_email || '';
      const roleLabel = (m.role_id === 'community_admin' || m.role === 'community_admin') ? 'Admin' : 'Field Worker';
      const escapedId = escapeHtml(m.id).replace(/"/g, '&quot;');

      return `
        <div class="ios-row" style="cursor:default;padding:12px 14px;">
          <div class="ios-row-body">
            <span class="ios-row-title">${escapeHtml(name)}</span>
            <span class="ios-row-sub">${escapeHtml(email)} · ${roleLabel}</span>
          </div>
          <div style="display:flex;gap:6px;">
            <button type="button" class="ios-chip-btn primary" onclick="window.app.reviewPendingMembership('${escapedId}', 'approve')">Approve</button>
            <button type="button" class="ios-chip-btn danger" onclick="window.app.reviewPendingMembership('${escapedId}', 'reject')">Reject</button>
          </div>
        </div>
      `;
    }).join('');
  } catch (err) {
    wrap.style.display = 'none';
  }
}

export async function reviewPendingMembership(membershipId, decision) {
  let reason = null;
  if (decision === 'reject') {
    const inputReason = prompt('Rejection reason (optional):');
    if (inputReason === null) return;
    reason = inputReason.trim() || null;
  }

  try {
    const res = await api.reviewMembership(membershipId, decision, reason);
    if (!res.success) {
      throw new Error(res.message || `Failed to ${decision} membership.`);
    }
    toast(`Membership request ${decision === 'approve' ? 'approved' : 'rejected'}.`);
    await loadPendingMemberships();
    await loadTeamMembers();
  } catch (err) {
    toast(`Review failed: ${err.message || 'Error'}`, true);
  }
}

export async function loadCommunityInvites() {
  const wrap = $('team-invitations-wrap');
  const listEl = $('team-invites-list');
  const countEl = $('team-invites-count');
  if (!wrap || !listEl) return;

  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
  if (!commId) {
    wrap.style.display = 'none';
    return;
  }

  try {
    const res = await api.listCommunityInvites(commId);
    const invites = (res && res.invitations) ? res.invitations : (res && res.invites ? res.invites : []);
    if (countEl) countEl.textContent = invites.length;

    if (invites.length === 0) {
      listEl.innerHTML = `<div style="text-align:center;padding:10px;color:#64748B;font-size:12px;background:#F8FAFC;border-radius:10px;">No active invitations created yet.</div>`;
      return;
    }

    listEl.innerHTML = invites.map(inv => {
      const roleLabel = (inv.role_id === 'community_admin' || inv.role === 'community_admin') ? 'Community Admin' : 'Worker';
      const uses = `${inv.use_count || 0}/${inv.max_uses || 1}`;
      const isExpired = inv.expires_at && new Date(inv.expires_at) < new Date();
      const statusText = inv.is_revoked ? 'Revoked' : (isExpired ? 'Expired' : 'Active');
      const statusBg = inv.is_revoked || isExpired ? '#FEE2E2;color:#991B1B' : '#DCFCE7;color:#15803D';
      const escapedId = escapeHtml(inv.id).replace(/"/g, '&quot;');

      return `
        <div style="background:#fff;border:1px solid #E2E8F0;border-radius:12px;padding:8px 12px;display:flex;align-items:center;justify-content:space-between;gap:8px;">
          <div>
            <code style="font-size:12px;font-weight:700;color:#1D4ED8;">${escapeHtml(inv.code)}</code>
            <div style="font-size:11px;color:#64748B;margin-top:2px;">
              Role: <b>${roleLabel}</b> · Uses: ${uses} ${inv.requires_admin_approval ? '· Approval Required' : ''}
            </div>
          </div>
          <div style="display:flex;align-items:center;gap:6px;">
            <span class="tag" style="background:${statusBg};font-size:10px;">${statusText}</span>
            ${!inv.is_revoked && !isExpired ? `
              <button type="button" class="btn ghost" style="width:auto;padding:2px 8px;font-size:11px;color:#DC2626;border-color:#FCA5A5;" onclick="window.app.revokeCommunityInviteAction('${escapedId}')">
                Revoke
              </button>
            ` : ''}
          </div>
        </div>
      `;
    }).join('');
  } catch (err) {
    console.warn('[COMMUNITY] Failed to load invites:', err);
    if (err?.status === 403) wrap.style.display = 'none';
  }
}

export async function revokeCommunityInviteAction(inviteId) {
  if (!confirm('Are you sure you want to revoke this invitation code?')) return;
  try {
    await api.revokeCommunityInvite(inviteId);
    toast('Invitation code revoked.');
    await loadCommunityInvites();
  } catch (err) {
    toast(`Failed to revoke invitation: ${err.message || 'Error'}`, true);
  }
}

let _lastAdminNotifAt = 0;
export async function loadAdminNotifications(force = false) {
  const role = getCurrentUserRole();
  if (role !== 'community_admin') return null;
  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || localStorage.getItem('clinic_community_id') || null;
  if (!commId || /^(comm_default|comm_main_hub|org_default|comm_demo)$/i.test(commId)) return null;
  const now = Date.now();
  if (!force && state.adminNotifications && (now - _lastAdminNotifAt) < 4000) {
    return state.adminNotifications;
  }
  try {
    const notif = await api.getCommunityNotifications(commId);
    _lastAdminNotifAt = Date.now();
    state.adminNotifications = notif;
    if ($('header-notif-count') && notif && typeof notif.unread_count === 'number') {
      $('header-notif-count').textContent = notif.unread_count;
      $('header-notif-count').style.display = notif.unread_count > 0 ? 'flex' : 'none';
    }
    if ($('pulse-attention-dot') && notif) {
      $('pulse-attention-dot').style.display = notif.unread_count > 0 ? 'inline-block' : 'none';
    }
    return notif;
  } catch (_) {
    return null;
  }
}

export async function openNotificationsModal() {
  const role = getCurrentUserRole();
  if (role !== 'community_admin') {
    go('records');
    return;
  }
  const modal = $('admin-notifications-modal');
  const body = $('admin-notifications-body');
  if (!modal || !body) {
    go('records');
    return;
  }
  modal.style.display = 'flex';
  body.innerHTML = '<div style="text-align:center;padding:16px;color:#64748B;font-size:12.5px;">Loading alerts…</div>';
  const notif = await loadAdminNotifications(true);
  if (!notif) {
    body.innerHTML = '<div style="text-align:center;padding:16px;color:#64748B;font-size:12.5px;">No notifications available right now.</div>';
    return;
  }

  const parts = [];
  if ((notif.pending_memberships || []).length > 0) {
    parts.push(`
        <div style="background:#FFFBEB;border:1px solid #FDE68A;border-radius:12px;padding:10px 12px;">
          <b style="font-size:12.5px;color:#92400E;display:block;margin-bottom:6px;">⏳ Pending Membership Requests (${notif.pending_memberships_count})</b>
          <div style="display:flex;flex-direction:column;gap:6px;">
            ${notif.pending_memberships.map(m => `
              <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;background:#fff;padding:6px 8px;border-radius:8px;">
                <span>User <code>${escapeHtml(String(m.user_id || '').slice(0, 12))}</code> · ${escapeHtml(m.role_id || 'worker')}</span>
                <button class="btn" style="width:auto;padding:3px 10px;font-size:11px;" onclick="window.app.closeNotificationsModal();window.app.openTeamManagementModal();">Review</button>
              </div>
            `).join('')}
          </div>
        </div>
      `);
  }

  if ((notif.quality_alerts || []).length > 0) {
    parts.push(`
        <div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:12px;padding:10px 12px;">
          <b style="font-size:12.5px;color:#991B1B;display:block;margin-bottom:6px;">⚠️ Blurry / Quality-Bypassed Scans (${notif.quality_alerts_count})</b>
          <div style="display:flex;flex-direction:column;gap:6px;">
            ${notif.quality_alerts.slice(0, 5).map(q => `
              <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;background:#fff;padding:6px 8px;border-radius:8px;">
                <span><b>${escapeHtml(q.person_name)}</b> · by ${escapeHtml(String(q.scanned_by).slice(0, 18))}</span>
                <button class="btn ghost" style="width:auto;padding:3px 8px;font-size:11px;" onclick="window.app.closeNotificationsModal();window.app.openReview('${escapeHtml(q.record_id)}');">Inspect</button>
              </div>
            `).join('')}
          </div>
        </div>
      `);
  }

  parts.push(`
      <div style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:12px;padding:10px 12px;display:flex;justify-content:space-between;align-items:center;">
        <div>
          <b style="font-size:12.5px;color:#1E40AF;">⏳ Pending Admin Review</b>
          <div style="font-size:11.5px;color:#3B82F6;">${notif.needs_review_count || 0} record(s) awaiting verification</div>
        </div>
        <button class="btn" style="width:auto;padding:5px 12px;font-size:11.5px;" onclick="window.app.closeNotificationsModal();window.app.go('records');">View</button>
      </div>
    `);
  body.innerHTML = parts.join('');
}

export function closeNotificationsModal() {
  const modal = $('admin-notifications-modal');
  if (modal) modal.style.display = 'none';
}

export async function loadWorkerActivity() {
  const wrap = $('team-worker-activity-wrap');
  const listEl = $('team-worker-activity-list');
  if (!wrap || !listEl) return;
  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
  if (!commId) {
    wrap.style.display = 'none';
    return;
  }
  try {
    const res = await api.getWorkerActivity(commId);
    const workers = (res && res.workers) ? res.workers : [];
    if (workers.length === 0) {
      listEl.innerHTML = '<div style="text-align:center;padding:10px;color:#64748B;font-size:12px;background:#F8FAFC;border-radius:10px;">No scanning activity recorded yet.</div>';
      return;
    }
    listEl.innerHTML = workers.map(w => {
      const lastStr = w.last_scan_at ? w.last_scan_at.slice(0, 16).replace('T', ' ') : 'No scans yet';
      const roleBadge = w.role === 'community_admin' ? 'Admin' : 'Worker';
      return `
          <div style="background:#fff;border:1px solid #E2E8F0;border-radius:10px;padding:9px 12px;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:3px;">
              <b style="font-size:12.5px;color:#0F172A;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(w.full_name)} <small style="color:#64748B;font-weight:600;">(${roleBadge})</small></b>
              <small style="font-size:10.5px;color:#64748B;white-space:nowrap;flex-shrink:0;">${escapeHtml(lastStr)}</small>
            </div>
            <small style="font-size:11px;color:#64748B;display:block;">Today: <b>${w.scans_today}</b> · Total: <b>${w.total_scans}</b> · To Check: <b>${w.needs_review_count}</b> · Bypassed: <b>${w.quality_bypassed_count}</b></small>
          </div>
        `;
    }).join('');
  } catch (err) {
    console.warn('[COMMUNITY] Failed to load worker activity:', err);
    if (err?.status === 403) wrap.style.display = 'none';
  }
}

export async function loadTeamMembers() {
  const listEl = $('team-members-list');
  const countEl = $('team-members-count');
  if (!listEl) return;

  listEl.innerHTML = `<div style="text-align:center;padding:14px;color:#64748B;font-size:12.5px;">Loading team…</div>`;

  try {
    const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
    const [memRes, actRes] = await Promise.all([
      api.getCommunityMembers(commId).catch(() => ({ members: [] })),
      api.getWorkerActivity(commId).catch(() => ({ workers: [] }))
    ]);
    const members = (memRes && memRes.members) ? memRes.members : [];
    const activityByKey = new Map();
    ((actRes && actRes.workers) || []).forEach(w => {
      if (w.user_id) activityByKey.set(String(w.user_id).toLowerCase(), w);
      if (w.full_name) activityByKey.set(String(w.full_name).toLowerCase(), w);
    });

    if (countEl) countEl.textContent = members.length;

    if (members.length === 0) {
      listEl.innerHTML = `<div style="text-align:center;padding:16px;color:#64748B;font-size:12.5px;">No team members or field workers joined yet. Share a Camp Code above!</div>`;
      return;
    }

    listEl.innerHTML = members.map(m => {
      const isCurrent = state.doctorProfile && (m.id === state.doctorProfile.id || (m.email && m.email === state.doctorProfile.email));
      const isMemberAdmin = m.community_role === 'community_admin';
      const roleLabel = isMemberAdmin ? 'Admin' : 'Worker';
      const roleBg = isMemberAdmin ? '#FDF2F8;color:#BE185D' : '#ECFEFF;color:#0E7490';
      const initial = (m.full_name || 'U').replace(/^Dr\.?\s*/i, '').charAt(0) || 'U';
      const act = activityByKey.get(String(m.auth_id || m.id || '').toLowerCase()) || activityByKey.get(String(m.full_name || '').toLowerCase());
      const scanStat = act ? `${act.total_scans || 0} scans (${act.scans_today || 0} today)` : '';

      const subParts = [];
      if (m.camp_name) {
        subParts.push(`Camp: ${escapeHtml(m.camp_name)}${m.camp_code ? ` (${escapeHtml(m.camp_code)})` : ''}`);
      } else if (m.email && !String(m.email).endsWith('@worker.camp')) {
        subParts.push(escapeHtml(m.email));
      } else if (m.specialization) {
        subParts.push(escapeHtml(m.specialization));
      }
      if (scanStat) subParts.push(scanStat);

      return `
        <div class="ios-row" style="cursor:default;padding:12px 14px;gap:10px;">
          <div style="width:36px;height:36px;border-radius:50%;background:${isMemberAdmin ? '#FDF2F8' : '#F1F5F9'};color:${isMemberAdmin ? '#D81B60' : '#0F172A'};display:flex;align-items:center;justify-content:center;font-weight:700;font-size:14px;flex-shrink:0;">
            ${escapeHtml(initial.toUpperCase())}
          </div>
          <div class="ios-row-body">
            <span class="ios-row-title">${escapeHtml(m.full_name || m.email || 'Member')}${isCurrent ? ' <span style="font-size:10.5px;color:#64748B;font-weight:500;">(You)</span>' : ''}</span>
            <span class="ios-row-sub">${subParts.join(' · ') || roleLabel}</span>
          </div>
          <span style="background:${roleBg};font-size:10.5px;font-weight:700;padding:3px 9px;border-radius:99px;flex-shrink:0;">
            ${roleLabel}
          </span>
          ${!isCurrent ? `
            <button type="button" class="ios-chip-btn danger" style="padding:4px 9px;font-size:11px;" onclick="window.app.revokeTeamMember('${escapeHtml(m.id)}')">
              Remove
            </button>
          ` : ''}
        </div>
      `;
    }).join('');
  } catch (err) {
    listEl.innerHTML = `<div style="text-align:center;padding:14px;color:#DC2626;font-size:12px;">Failed to load team: ${escapeHtml(err.message || 'Error')}</div>`;
  }
}

export async function sendTeamInvite() {
  const emailInput = $('team-invite-email');
  const roleSelect = $('team-invite-role');
  const email = emailInput ? emailInput.value.trim() : '';
  const role = roleSelect ? roleSelect.value : 'doctor';
  const box = $('team-invite-created-box');

  const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;

  try {
    const res = await api.createCommunityInvite({
      community_id: commId,
      role: role,
      email: email || undefined
    });
    const invCode = res.invite_code || res.invitation?.code || res.invite?.code || 'INV-CODE';
    if (box) {
      box.style.display = 'block';
      box.innerHTML = `
        <b>✅ Invite Generated!</b>
        <div style="margin-top:4px;">Share this secure invitation code${email ? ` with <code>${escapeHtml(email)}</code>` : ''}:</div>
        <div style="font-size:15px;font-weight:800;letter-spacing:1px;font-family:monospace;margin:6px 0;color:#1D4ED8;word-break:break-all;">
          ${escapeHtml(invCode)}
        </div>
        <small style="color:#64748B;">128-bit cryptographically secure code · Valid for 72 hours.</small>
      `;
    }
    toast(`Invite code created!`);
    if (emailInput) emailInput.value = '';
    await loadCommunityInvites();
  } catch (err) {
    toast('Failed to generate invite: ' + (err.message || 'Error'), true);
  }
}

export async function rotateTeamWorkspaceCode() {
  if (!confirm('Are you sure you want to rotate the workspace join code? Prior camp codes will no longer admit new attendees.')) {
    return;
  }

  try {
    const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
    const res = await api.rotateCommunityCode(commId);
    const newCode = res.community?.code || res.community_code || res.new_code;
    if (newCode) {
      if ($('team-modal-active-code')) $('team-modal-active-code').textContent = newCode;
      if ($('settings-hub-code-sub')) $('settings-hub-code-sub').textContent = `Community Code: ${newCode}`;
      if ($('comm-active-code')) $('comm-active-code').textContent = newCode;
      localStorage.setItem('clinic_community_code', newCode);
      if (state.doctorProfile) state.doctorProfile.community_code = newCode;
    }
    toast('Workspace Join Code rotated successfully! 🔄');
  } catch (err) {
    toast('Failed to rotate code: ' + (err.message || 'Error'), true);
  }
}

export async function revokeTeamMember(doctorId) {
  if (!doctorId) return;
  if (!confirm('Revoke access for this team member? They will be removed from this workspace.')) {
    return;
  }

  try {
    const commId = state.activeCommunity?.community_id || state.activeCommunity?.id || state.doctorProfile?.community_id;
    await api.revokeCommunityMember(commId, doctorId);
    toast('Member access revoked.');
    await loadTeamMembers();
  } catch (err) {
    toast('Failed to revoke access: ' + (err.message || 'Error'), true);
  }
}

// ==========================================================================
// Signature Pad Controller & Camp Analytics
// ==========================================================================

let signatureCanvas = null;
let signatureCtx = null;
let isDrawingSignature = false;

export function initSignaturePad() {
  const canvas = $('doctor-sig-canvas');
  if (!canvas) return;
  signatureCanvas = canvas;
  signatureCtx = canvas.getContext('2d');

  const rect = canvas.getBoundingClientRect();
  canvas.width = rect.width || 340;
  canvas.height = rect.height || 120;

  signatureCtx.lineWidth = 2.5;
  signatureCtx.lineCap = 'round';
  signatureCtx.lineJoin = 'round';
  signatureCtx.strokeStyle = '#D81B60';

  if (canvas._sigInitialized) return;
  canvas._sigInitialized = true;

  function getPos(e) {
    const cRect = canvas.getBoundingClientRect();
    const clientX = e.touches ? e.touches[0].clientX : e.clientX;
    const clientY = e.touches ? e.touches[0].clientY : e.clientY;
    return {
      x: (clientX - cRect.left) * (canvas.width / cRect.width),
      y: (clientY - cRect.top) * (canvas.height / cRect.height)
    };
  }

  function startDraw(e) {
    e.preventDefault();
    isDrawingSignature = true;
    const pos = getPos(e);
    signatureCtx.beginPath();
    signatureCtx.moveTo(pos.x, pos.y);
  }

  function draw(e) {
    if (!isDrawingSignature) return;
    e.preventDefault();
    const pos = getPos(e);
    signatureCtx.lineTo(pos.x, pos.y);
    signatureCtx.stroke();
  }

  function stopDraw(e) {
    if (!isDrawingSignature) return;
    e.preventDefault();
    isDrawingSignature = false;
    signatureCtx.closePath();
    if ($('rev-doc-sign')) {
      $('rev-doc-sign').value = `Digitally Signed by ${state.doctorName || 'Camp Admin'}`;
    }
  }

  canvas.addEventListener('mousedown', startDraw);
  canvas.addEventListener('mousemove', draw);
  window.addEventListener('mouseup', stopDraw);

  canvas.addEventListener('touchstart', startDraw, { passive: false });
  canvas.addEventListener('touchmove', draw, { passive: false });
  window.addEventListener('touchend', stopDraw, { passive: false });
}

export function clearSignature() {
  if (!signatureCanvas || !signatureCtx) {
    signatureCanvas = $('doctor-sig-canvas');
    if (signatureCanvas) signatureCtx = signatureCanvas.getContext('2d');
  }
  if (signatureCanvas && signatureCtx) {
    signatureCtx.clearRect(0, 0, signatureCanvas.width, signatureCanvas.height);
  }
  if ($('rev-doc-sign')) {
    $('rev-doc-sign').value = 'Not Signed';
  }
}

export async function renderAnalytics() {
  // Guard: Don't render analytics without authentication or for Field Workers
  const authToken = localStorage.getItem('auth_token');
  if (!authToken) {
    console.warn('[renderAnalytics] No auth token found, redirecting to landing');
    go('landing');
    return;
  }
  if (getCurrentUserRole() === 'worker') {
    go('home', true);
    return;
  }

  try {
    // Populate Camp Filter Select dropdown cleanly every time Analytics opens
    const select = $('analytics-camp-select');
    if (select) {
      const prevVal = state.analyticsCampId !== undefined ? state.analyticsCampId : (state.selectedCampId || '');
      const camps = await api.getCamps().catch(() => []);
      select.innerHTML = '<option value="">All Outreach Camps</option>';
      camps.forEach(c => {
        const opt = document.createElement('option');
        opt.value = c.id;
        const cnt = c.total_scanned ?? 0;
        opt.textContent = c.name ? `${c.name} (${cnt})` : `Camp ${c.id.slice(-6)} (${cnt})`;
        select.appendChild(opt);
      });
      if (prevVal && camps.some(c => c.id === prevVal)) {
        select.value = prevVal;
      } else {
        select.value = '';
      }
    }

    const selectedCampId = select ? select.value : (state.analyticsCampId ?? state.selectedCampId);
    const [data, campRecords] = await Promise.all([
      api.getCampAnalytics(selectedCampId || null),
      api.getRecords(selectedCampId || null, null).catch(() => [])
    ]);
    if (!data) return;

    const total = data.total_patients || 0;
    if ($('analytics-total-kpi')) $('analytics-total-kpi').textContent = String(total);
    if ($('analytics-reviewed-kpi')) $('analytics-reviewed-kpi').textContent = String(data.reviewed || 0);
    if ($('analytics-pending-kpi')) $('analytics-pending-kpi').textContent = String(data.needs_review || 0);
    if ($('analytics-patient-count')) {
      $('analytics-patient-count').textContent = `${total} Patient${total === 1 ? '' : 's'}`;
    }
    if ($('analytics-empty-banner')) {
      $('analytics-empty-banner').style.display = total === 0 ? 'block' : 'none';
    }

    // Dynamic Blood Pressure Triage Percentages (zero fake fallbacks)
    const bpNorm = total > 0 ? Math.round(data.bp_normal_pct ?? 0) : 0;
    const bpPre = total > 0 ? Math.round(data.bp_prehypertension_pct ?? 0) : 0;
    const bpHtn = total > 0 ? Math.round(data.bp_hypertension_pct ?? 0) : 0;

    if ($('analytics-bp-normal-pct')) $('analytics-bp-normal-pct').textContent = `${bpNorm}%`;
    if ($('analytics-bp-normal-bar')) $('analytics-bp-normal-bar').style.width = `${bpNorm}%`;

    if ($('analytics-bp-prehtn-pct')) $('analytics-bp-prehtn-pct').textContent = `${bpPre}%`;
    if ($('analytics-bp-prehtn-bar')) $('analytics-bp-prehtn-bar').style.width = `${bpPre}%`;

    if ($('analytics-bp-htn-pct')) $('analytics-bp-htn-pct').textContent = `${bpHtn}%`;
    if ($('analytics-bp-htn-bar')) $('analytics-bp-htn-bar').style.width = `${bpHtn}%`;

    // BMI Staging (zero fake fallbacks)
    const bmiUnder = total > 0 ? Math.round(data.bmi_underweight_pct ?? 0) : 0;
    const bmiNorm = total > 0 ? Math.round(data.bmi_normal_pct ?? 0) : 0;
    const bmiOver = total > 0 ? Math.round(data.bmi_overweight_pct ?? 0) : 0;

    if ($('analytics-bmi-under-pct')) $('analytics-bmi-under-pct').textContent = `${bmiUnder}%`;
    if ($('analytics-bmi-under-bar')) $('analytics-bmi-under-bar').style.width = `${bmiUnder}%`;

    if ($('analytics-bmi-normal-pct')) $('analytics-bmi-normal-pct').textContent = `${bmiNorm}%`;
    if ($('analytics-bmi-normal-bar')) $('analytics-bmi-normal-bar').style.width = `${bmiNorm}%`;

    if ($('analytics-bmi-over-pct')) $('analytics-bmi-over-pct').textContent = `${bmiOver}%`;
    if ($('analytics-bmi-over-bar')) $('analytics-bmi-over-bar').style.width = `${bmiOver}%`;

    // Dental, Vision, ATR & Pallor prevalence
    const dentalPct = total > 0 ? Math.round(data.dental_caries_pct ?? 0) : 0;
    const visionPct = total > 0 ? Math.round(data.vision_deficit_pct ?? 0) : 0;
    const atrPct = total > 0 ? Math.round(data.atr_flagged_pct ?? 0) : 0;
    const pallorCount = data.pallor_indicators?.pallor_positive || 0;
    const pallorPct = total > 0 ? Math.round(data.pallor_positive_pct ?? ((pallorCount / total) * 100)) : 0;
    if ($('analytics-dental-pct')) $('analytics-dental-pct').textContent = `${dentalPct}%`;
    if ($('analytics-vision-pct')) $('analytics-vision-pct').textContent = `${visionPct}%`;
    if ($('analytics-atr-pct')) $('analytics-atr-pct').textContent = `${atrPct}%`;
    if ($('analytics-atr-sub')) {
      const recCnt = data.atr_recorded_count || 0;
      const flgCnt = data.atr_flagged_count || 0;
      $('analytics-atr-sub').textContent = recCnt > 0 ? `${flgCnt}/${recCnt} flagged` : 'Scoliosis Flag';
    }
    if ($('analytics-pallor-pct')) $('analytics-pallor-pct').textContent = `${pallorPct}%`;
    if ($('analytics-pallor-sub')) $('analytics-pallor-sub').textContent = `${pallorCount} of ${total} screened`;

    // Detailed Vitals Summary
    const vit = data.vitals_summary || {};
    if ($('analytics-vitals-badge')) {
      $('analytics-vitals-badge').textContent = `${vit.bp_recorded || 0} BP · ${vit.pulse_recorded || 0} Pulse`;
    }
    if ($('analytics-vitals-detail')) {
      const vitChips = [];
      if (vit.avg_height_cm > 0) vitChips.push(`<span class="tag" style="background:#ECFDF5;color:#065F46;font-size:11px;">Avg Height: <b>${vit.avg_height_cm} cm</b> (${vit.height_recorded})</span>`);
      if (vit.avg_weight_kg > 0) vitChips.push(`<span class="tag" style="background:#ECFDF5;color:#065F46;font-size:11px;">Avg Weight: <b>${vit.avg_weight_kg} kg</b> (${vit.weight_recorded})</span>`);
      if (vit.avg_pulse_bpm > 0) vitChips.push(`<span class="tag" style="background:#EFF6FF;color:#1E40AF;font-size:11px;">Avg Pulse: <b>${vit.avg_pulse_bpm} bpm</b></span>`);
      if (vit.pulse_abnormal > 0) vitChips.push(`<span class="tag" style="background:#FEF2F2;color:#991B1B;font-size:11px;">Pulse Flagged: <b>${vit.pulse_abnormal}</b></span>`);
      if (vit.avg_systolic > 0) vitChips.push(`<span class="tag" style="background:#F8FAFC;color:#0F172A;font-size:11px;">Avg BP: <b>${Math.round(vit.avg_systolic)}/${Math.round(vit.avg_diastolic || 0)}</b></span>`);
      if (vit.waist_recorded > 0) vitChips.push(`<span class="tag" style="background:#F1F5F9;color:#334155;font-size:11px;">Waist Recorded: <b>${vit.waist_recorded}</b></span>`);
      if ((vit.vital_signs_normal || 0) + (vit.vital_signs_abnormal || 0) > 0) {
        vitChips.push(`<span class="tag" style="background:#F1F5F9;color:#0F172A;font-size:11px;">Vital Status: <b>${vit.vital_signs_normal || 0} Normal</b> / <b style="color:#DC2626;">${vit.vital_signs_abnormal || 0} Abn</b></span>`);
      }
      $('analytics-vitals-detail').innerHTML = vitChips.length ? vitChips.join('') : '<span>No vitals data recorded yet.</span>';
    }

    // Detailed Ears / Otoscopy Screening
    const ear = data.ear_screening || {};
    if ($('analytics-ears-badge')) {
      $('analytics-ears-badge').textContent = `${Math.round(ear.abnormal_pct ?? 0)}% Abnormal (${ear.abnormal || 0}/${ear.examined || 0})`;
    }
    if ($('analytics-ears-detail')) {
      const earChips = [];
      if (ear.examined > 0) {
        earChips.push(`<span class="tag" style="background:#ECFDF5;color:#065F46;font-size:11px;">Normal/NAD: <b>${ear.normal || 0}</b></span>`);
        earChips.push(`<span class="tag" style="background:${(ear.abnormal || 0) > 0 ? '#FEF2F2' : '#F1F5F9'};color:${(ear.abnormal || 0) > 0 ? '#991B1B' : '#334155'};font-size:11px;">Abnormal: <b>${ear.abnormal || 0}</b> (R:${ear.right_abnormal || 0} · L:${ear.left_abnormal || 0} · Bilat:${ear.bilateral_abnormal || 0})</span>`);
        if (ear.wax > 0) earChips.push(`<span class="tag" style="background:#FFFBEB;color:#92400E;font-size:11px;">Wax: <b>${ear.wax}</b></span>`);
        if (ear.ear_discharge > 0) earChips.push(`<span class="tag" style="background:#FEF2F2;color:#991B1B;font-size:11px;">Ear Discharge: <b>${ear.ear_discharge}</b></span>`);
        if (ear.foreign_body > 0) earChips.push(`<span class="tag" style="background:#FEF2F2;color:#991B1B;font-size:11px;">Foreign Body: <b>${ear.foreign_body}</b></span>`);
        if (ear.tm_perforation > 0) earChips.push(`<span class="tag" style="background:#FEF2F2;color:#991B1B;font-size:11px;">TM Perforation: <b>${ear.tm_perforation}</b></span>`);
        if (ear.other_findings > 0) earChips.push(`<span class="tag" style="background:#F3E8FF;color:#6B21A8;font-size:11px;">Other Findings: <b>${ear.other_findings}</b></span>`);
      }
      $('analytics-ears-detail').innerHTML = earChips.length ? earChips.join('') : '<span>No ear screening data recorded yet.</span>';
    }

    // Detailed Dental Breakdown
    const denDet = data.dental_detailed || {};
    if ($('analytics-dental-badge')) {
      $('analytics-dental-badge').textContent = `${dentalPct}% Abnormal (${denDet.abnormal || 0}/${total})`;
    }
    if ($('analytics-dental-detail')) {
      const denChips = [
        `<span class="tag" style="background:#ECFDF5;color:#065F46;font-size:11px;">Healthy: <b>${denDet.healthy || 0}</b></span>`,
        `<span class="tag" style="background:${(denDet.abnormal || 0) > 0 ? '#FCE7F3' : '#F1F5F9'};color:${(denDet.abnormal || 0) > 0 ? '#9D174D' : '#334155'};font-size:11px;">Abnormal: <b>${denDet.abnormal || 0}</b></span>`
      ];
      Object.entries(denDet.conditions || {}).forEach(([cond, cnt]) => {
        if (cnt > 0) {
          denChips.push(`<span class="tag" style="background:#FFF1F2;color:#BE123C;font-size:11px;">${escapeHtml(cond)}: <b>${cnt}</b></span>`);
        }
      });
      $('analytics-dental-detail').innerHTML = total > 0 ? denChips.join('') : '<span>No dental data recorded yet.</span>';
    }

    // Detailed Clinical Assessment & Systemic ENT
    const asmt = data.assessment_summary || {};
    if ($('analytics-assessment-badge')) {
      $('analytics-assessment-badge').textContent = `${asmt.overall_flagged || 0} Flagged · ${asmt.overall_normal || 0} Clear`;
    }
    if ($('analytics-assessment-detail')) {
      const asmtPairs = [
        ['Gait', asmt.gait_normal || 0, asmt.gait_abnormal || 0],
        ['Nose', asmt.nose_normal || 0, asmt.nose_abnormal || 0],
        ['Throat', asmt.throat_normal || 0, asmt.throat_abnormal || 0],
        ['Skin', asmt.skin_normal || 0, asmt.skin_abnormal || 0],
        ['Hair', asmt.hair_normal || 0, asmt.hair_abnormal || 0],
        ['Other Systems', asmt.other_systems_normal || 0, asmt.other_systems_abnormal || 0],
      ];
      const asmtChips = asmtPairs
        .filter(([, n, a]) => n + a > 0)
        .map(([lbl, n, a]) => `<span class="tag" style="background:${a > 0 ? '#FFF7ED' : '#ECFDF5'};color:${a > 0 ? '#9A3412' : '#065F46'};font-size:11px;">${lbl}: <b>${n} NAD</b> / <b style="color:#DC2626;">${a} Abn</b></span>`);
      $('analytics-assessment-detail').innerHTML = asmtChips.length ? asmtChips.join('') : '<span>No systemic assessment data recorded yet.</span>';
    }

    // Demographics & Age Mix
    if ($('analytics-avg-age')) {
      $('analytics-avg-age').textContent = data.avg_age > 0 ? `Avg Age: ${data.avg_age} yrs` : 'Avg Age: --';
    }
    const demoBox = $('analytics-demographics-chips');
    if (demoBox) {
      const gDist = data.gender_distribution || {};
      const aDist = data.age_distribution || {};
      const chips = [
        ...Object.entries(gDist).filter(([, v]) => v > 0).map(([k, v]) => `<span class="tag" style="background:#F1F5F9;color:#0F172A;font-size:11px;">${escapeHtml(k)}: <b>${v}</b></span>`),
        ...Object.entries(aDist).filter(([, v]) => v > 0).map(([k, v]) => `<span class="tag" style="background:#EEF2FF;color:#3730A3;font-size:11px;">Age ${escapeHtml(k)}: <b>${v}</b></span>`)
      ];
      demoBox.innerHTML = chips.length > 0 ? chips.join('') : '<span>No demographic data yet.</span>';
    }

    // Daily Intake Volume
    const dailyBox = $('analytics-daily-volume');
    if (dailyBox) {
      const dv = Array.isArray(data.daily_volume) ? data.daily_volume.slice(-6) : [];
      dailyBox.innerHTML = dv.length > 0
        ? dv.map(d => `<span class="tag" style="background:#ECFDF5;color:#065F46;font-size:11px;">${escapeHtml(d.date)}: <b>${d.count}</b></span>`).join('')
        : '<span>No daily volume recorded yet.</span>';
    }

    // Referral breakdown chips
    const refBox = $('analytics-referrals-summary');
    if (refBox) {
      const rb = data.referral_breakdown || {};
      const entries = Object.entries(rb).filter(([k, v]) => v > 0 && k !== 'No Referral Required');
      if (entries.length === 0) {
        refBox.innerHTML = '<span>No specialty referrals recorded yet.</span>';
      } else {
        refBox.innerHTML = entries
          .map(([k, v]) => `<span class="tag" style="background:#EFF6FF;color:#1E40AF;font-size:11px;">${escapeHtml(k)}: <b>${v}</b></span>`)
          .join('');
      }
    }

    // Abnormal / Flagged Patients viewer
    const abListEl = $('analytics-abnormal-list');
    const abCountEl = $('analytics-abnormal-count');
    if (abListEl) {
      const recs = Array.isArray(campRecords) ? campRecords : [];
      const isNormalVal = (v) => {
        if (v === null || v === undefined) return true;
        const s = String(v).trim().toLowerCase();
        return !s || s === 'normal' || s === 'nad' || s === 'wnl' || s === 'nil' || s === 'none' || s === 'n/a' || s === 'no' || s === 'clear' || s === 'no referral required';
      };
      const abnormalRows = [];
      recs.forEach(r => {
        const reasons = [];
        const alerts = Array.isArray(r.paediatric_alerts) ? r.paediatric_alerts : [];
        alerts.forEach(a => {
          const msg = typeof a === 'string' ? a : (a.message || a.label || a.type || '');
          if (msg) reasons.push(msg);
        });
        if (!isNormalVal(r.dental_status) && String(r.dental_status).toLowerCase().includes('abnormal')) {
          reasons.push(`Dental: ${r.dental_abnormality || 'Abnormal'}`);
        } else if (!isNormalVal(r.dental_abnormality) && !isNormalVal(r.dental_caries)) {
          reasons.push(`Dental: ${r.dental_abnormality || r.dental_caries}`);
        }
        if (!isNormalVal(r.gait_status) && String(r.gait_status).toLowerCase().includes('abnormal')) {
          reasons.push(`Gait: ${r.gait_details || 'Abnormal'}`);
        }
        if (!isNormalVal(r.vital_signs_status) && String(r.vital_signs_status).toLowerCase().includes('abnormal')) {
          reasons.push(`Vitals: ${r.vital_signs_details || 'Abnormal'}`);
        }
        const atrNum = parseFloat(r.spinal_caliper_atr);
        if (!Number.isNaN(atrNum) && atrNum >= 5) {
          reasons.push(`ATR ${atrNum}°`);
        }
        if (!isNormalVal(r.referral_details)) {
          reasons.push(`Ref: ${r.referral_details}`);
        }
        if (reasons.length > 0) {
          abnormalRows.push({ record: r, reasons: [...new Set(reasons)].slice(0, 3) });
        }
      });

      if (abCountEl) abCountEl.textContent = `${abnormalRows.length} Flagged`;
      if (abnormalRows.length === 0) {
        abListEl.innerHTML = '<span>No abnormal findings recorded in this selection.</span>';
      } else {
        abListEl.innerHTML = abnormalRows.slice(0, 50).map(({ record, reasons }) => `
          <div onclick="window.app.openReview('${escapeHtml(record.id)}')"
            style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:9px 10px;border-radius:10px;background:#FEF2F2;border:1px solid #FECACA;cursor:pointer;">
            <div style="min-width:0;">
              <b style="font-size:13px;color:#7F1D1D;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                ${escapeHtml(record.person_name || 'Unknown Patient')} ${record.age ? `(${escapeHtml(String(record.age))}y)` : ''}
              </b>
              <span style="font-size:11px;color:#991B1B;display:block;margin-top:2px;">
                ${reasons.map(rs => escapeHtml(rs)).join(' · ')}
              </span>
            </div>
            <span style="font-size:11px;font-weight:700;color:#B91C1C;white-space:nowrap;">View →</span>
          </div>
        `).join('');
      }
    }
  } catch (err) {
    console.warn('[Analytics] Error rendering camp statistics:', err);
  }
}

export async function onAnalyticsCampChanged() {
  const select = $('analytics-camp-select');
  state.analyticsCampId = select ? select.value : '';
  await renderAnalytics();
}

export async function downloadAnalyticsReport() {
  const btn = $('analytics-download-btn');
  const select = $('analytics-camp-select');
  const campId = select ? select.value : (state.analyticsCampId || '');
  let token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
  if (!token && typeof api !== 'undefined' && typeof api.refreshAuthSession === 'function') {
    token = (await api.refreshAuthSession()) || '';
  }
  if (!token) {
    toast('Please sign in to export analytics.', true);
    return;
  }
  const origText = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Exporting…';
  }
  const fetchExportTicket = async () => {
    let tRes = await fetch('/api/export/ticket', {
      method: 'POST',
      headers: { Authorization: `Bearer ${token.trim()}` }
    });
    if (tRes.status === 401 && typeof api !== 'undefined' && typeof api.refreshAuthSession === 'function') {
      const refreshed = await api.refreshAuthSession();
      if (refreshed) {
        token = refreshed.trim();
        tRes = await fetch('/api/export/ticket', {
          method: 'POST',
          headers: { Authorization: `Bearer ${token}` }
        });
      }
    }
    if (!tRes.ok) return '';
    const tData = await tRes.json();
    return (tData && tData.ticket) ? `&ticket=${encodeURIComponent(tData.ticket)}` : '';
  };
  try {
    const qs = campId ? `?format=pdf&camp_id=${encodeURIComponent(campId)}` : '?format=pdf';
    const relUrl = `/api/analytics/export${qs}`;
    const filename = campId ? `Clinical_Analytics_${campId.slice(0, 8)}.pdf` : 'Clinical_Analytics_All_Camps.pdf';
    const isMobile = /Android|iPhone|iPad|iPod|webOS/i.test(navigator.userAgent);

    if (window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function') {
      let ticketParam = '';
      try {
        ticketParam = await fetchExportTicket();
      } catch {}
      if (!ticketParam) {
        toast('Could not authorize mobile export ticket. Please try again.', true);
        return;
      }
      const absoluteDirectUrl = new URL(`${relUrl}${ticketParam}`, window.location.origin).href;
      window.ReactNativeWebView.postMessage(JSON.stringify({
        type: 'DOWNLOAD_FILE',
        url: absoluteDirectUrl,
        filename
      }));
      toast('Downloading Clinical Analytics PDF…');
    } else if (isMobile) {
      let ticketParam = '';
      try {
        ticketParam = await fetchExportTicket();
      } catch {}
      if (!ticketParam) {
        toast('Could not authorize mobile export ticket. Please try again.', true);
        return;
      }
      const a = document.createElement('a');
      a.href = `${relUrl}${ticketParam}`;
      a.setAttribute('download', filename);
      a.target = '_blank';
      document.body.appendChild(a);
      a.click();
      setTimeout(() => a.remove(), 1000);
      toast('Downloading Clinical Analytics PDF…');
    } else {
      let res = await fetch(relUrl, {
        headers: { Authorization: `Bearer ${token.trim()}` }
      });
      if (res.status === 401 && typeof api !== 'undefined' && typeof api.refreshAuthSession === 'function') {
        const refreshed = await api.refreshAuthSession();
        if (refreshed) {
          token = refreshed.trim();
          res = await fetch(relUrl, {
            headers: { Authorization: `Bearer ${token}` }
          });
        }
      }
      if (!res.ok) {
        throw new Error(`Export failed (${res.status})`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      toast('Clinical Analytics PDF downloaded');
    }
  } catch (err) {
    toast(err.message || 'Failed to download analytics PDF', true);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText || '⬇ Export PDF';
    }
  }
}

export async function eraseActiveRecord() {
  if (!state.activeRecord) return;
  const pName = state.activeRecord.person_name || 'this patient';
  if (!confirm(`Permanently erase clinical intake record for "${pName}"? Under the DPDP Act, all patient data and associated document images will be permanently erased.`)) {
    return;
  }
  try {
    await api.eraseRecord(state.activeRecord.id);
    toast('Patient data erased in compliance with DPDP Act.');
    await renderHome();
    go('home');
  } catch (err) {
    toast('Error erasing record: ' + err.message, true);
  }
}

export async function syncSupabaseCloud() {
  toast('Syncing records to Supabase Cloud…');
  const t0 = performance.now();
  try {
    const res = await api.syncSupabase();
    const s = (res && res.synced) || {};
    const cCount = s.camps ?? 0;
    const rCount = s.records ?? 0;
    const elapsedSec = ((performance.now() - t0) / 1000).toFixed(2);
    toast(`Synced ${cCount} camp(s) and ${rCount} record(s) in ${elapsedSec}s!`);
  } catch (err) {
    toast(err?.data?.error || err.message || 'Supabase sync failed.', true);
  }
}

// ==========================================================================
// Utilities
// ==========================================================================

function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

function formatRelativeTime(isoString) {
  if (!isoString) return 'recently';
  try {
    const date = new Date(isoString);
    const now = new Date();
    const diffSec = Math.floor((now - date) / 1000);
    if (diffSec < 60) return 'just now';
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
    return `${Math.floor(diffSec / 86400)}d ago`;
  } catch {
    return 'recently';
  }
}

// ── Phase 4: Offline Queue Badge & Status helpers ────────────────────────
function _updateOfflineBadge(count) {
  // Update the floating offline banner badge
  const badge = document.getElementById('offline-queue-badge');
  if (badge) badge.textContent = count > 0 ? `${count} pending` : '';
  // Also update any persistent icon in the header if present
  const headerBadge = document.getElementById('header-offline-badge');
  if (headerBadge) {
    headerBadge.textContent = count > 0 ? String(count) : '';
    headerBadge.style.display = count > 0 ? 'inline-flex' : 'none';
  }
}

function showOfflineQueueStatus() {
  offlineQueue.length().then((n) => {
    if (n === 0) {
      toast('✅ Offline queue is empty — all scans uploaded.');
    } else {
      toast(`📵 ${n} scan(s) encrypted in offline queue. Will auto-sync on network restore.`);
    }
  });
}

let _realtimeRefreshTimer = null;
let _lastRealtimeRefreshAt = 0;

async function _executeRealtimeCampRefresh(event, currentCampId) {
  _lastRealtimeRefreshAt = Date.now();
  try {
    const [campsRes, statsRes] = await Promise.all([
      api.getCamps().catch(() => []),
      api.getStats().catch(() => null)
    ]);
    if (Array.isArray(campsRes)) {
      state.camps = campsRes;
      renderCampsList();
    }
    if (statsRes) {
      state.stats = statsRes;
      if ($('kpi-scanned')) $('kpi-scanned').textContent = statsRes.total_scanned ?? 0;
      if ($('kpi-tocheck')) $('kpi-tocheck').textContent = statsRes.to_check ?? 0;
      if ($('bento-tocheck-badge')) $('bento-tocheck-badge').textContent = `${statsRes.to_check ?? 0} to check`;
      if ($('kpi-verified')) $('kpi-verified').textContent = statsRes.reviewed ?? 0;
      loadAdminNotifications();
    }
    if (state.currentScreen === 'records') {
      const recordsRes = await api.getRecords(currentCampId, null).catch(() => []);
      if (Array.isArray(recordsRes)) {
        state.records = recordsRes;
        filterRecords();
      }
    }
    if (!event.silent && (event.event_type === 'RECORD_APPROVED' || event.event_type === 'INTAKE_COMPLETED')) {
      const label = event.event_type === 'RECORD_APPROVED' ? 'Record reviewed' : 'New screening recorded';
      toast(`⚡ Live update: ${label}`);
    }
  } catch (err) {
    console.debug('[Realtime] UI update error:', err);
  }
}

async function onRealtimeCampUpdate(event) {
  if (!event) return;
  const currentCampId = state.selectedCampId;
  if (currentCampId && event.camp_id && event.camp_id !== currentCampId) return;

  const elapsed = Date.now() - _lastRealtimeRefreshAt;
  if (_realtimeRefreshTimer) {
    clearTimeout(_realtimeRefreshTimer);
    _realtimeRefreshTimer = null;
  }
  if (elapsed >= 3000) {
    await _executeRealtimeCampRefresh(event, currentCampId);
    return;
  }
  _realtimeRefreshTimer = setTimeout(() => {
    _realtimeRefreshTimer = null;
    _executeRealtimeCampRefresh(event, state.selectedCampId);
  }, 3000 - elapsed);
}

export function openWorkerJoinCampModal() {
  const modal = $('worker-join-camp-modal');
  if (modal) modal.style.display = 'flex';
  const inp = $('worker-camp-code-input');
  if (inp) inp.value = '';
  const err = $('worker-camp-code-error');
  if (err) err.textContent = '';
}

export function closeWorkerJoinCampModal() {
  const modal = $('worker-join-camp-modal');
  if (modal) modal.style.display = 'none';
}

export async function submitWorkerJoinCamp() {
  const inp = $('worker-camp-code-input');
  const err = $('worker-camp-code-error');
  const code = (inp?.value || '').trim().toUpperCase();
  if (!code) {
    if (err) err.textContent = 'Please enter a valid camp code (e.g. CAMP-XXXXXX).';
    return;
  }
  try {
    const res = await api.joinCamp(code);
    if (res.community_id) {
      localStorage.setItem('clinic_community_id', res.community_id);
    }
    if (res.camp_id) {
      state.selectedCampId = res.camp_id;
    }
    toast(res.status === 'ALREADY_MEMBER' ? `Already assigned to ${res.camp_name || 'camp'}` : `Joined ${res.camp_name || 'camp'} successfully!`);
    closeWorkerJoinCampModal();
    await renderHome();
  } catch (e) {
    if (err) err.textContent = e?.data?.error || e.message || 'Failed to join camp';
  }
}

// Global App Export
window.app = {
  openWorkerJoinCampModal,
  closeWorkerJoinCampModal,
  submitWorkerJoinCamp,
  onRealtimeCampUpdate,
  toast,
  state,  // Export state so api.js can check currentScreen
  api,
  classifyFooterLocally,
  showUnsupportedModal,
  dismissUnsupportedModal,
  renderDynamicTemplateReview,
  switchDynamicReviewTab,
  renderStaticReview,
  go,
  goBack,
  login,
  setLoginRole,
  workerJoinLogin,
  register,
  setRegisterAccountType,
  openCommunityModal,
  closeCommunityModal,
  switchCommunityTab,
  verifyCommunityCode,
  acceptCommunityInvite,
  declineCommunityInvite,
  createCommunity,
  renderCommunityMemberships,
  switchActiveCommunity,
  loadUserMemberships,
  getSavedMemberships,
  triggerSessionTimeout,
  unlockSession,
  openCameraPermissionModal,
  closeCameraPermissionModal,
  requestCameraPermission,
  fallbackToUploadPhoto,
  loginDemo,
  logout,
  forgotPassword,
  promptSignUp,
  handleAuthDeepLink,
  parseAuthCallbackParams,
  handleResetPasswordSubmit,
  togglePasswordVisibility,
  clearClinicCache,
  toggleFrame,
  renderHome,
  selectActiveCamp,
  openCampPicker,
  isReactNativeApp,
  handleNativeScanMessage,
  startScan,
  retakeFromRecord,
  retakePage,
  backToScan,
  closeScan,
  flipCamera,
  uploadPhoto,
  captureCurrentPage,
  onFileUploaded,
  loadDemoSamples,
  swapScanPages,
  saveAndExtract,
  openReview,
  openRecord: openReview,
  toggleReviewDocs,
  switchReviewTab,
  switchWorkerLoginMode,
  saveWorkerPassword,
  initSignaturePad,
  clearSignature,
  approveAndSaveRecord,
  saveDraftReview,
  onVitalsChanged,
  updateAssessmentVitalsSummary,
  onConsentChanged,
  isFieldAbnormal,
  evaluateAndApplyFieldHighlighting,
  attachReviewFieldEventListeners,
  updateReviewClinicalAlerts,
  parseClinicalDate,
  calculateCompletedAge,
  markPhysicalExamNormal,
  showMissingConfirmationModal,
  closeMissingConfirmModal,
  confirmApproveDespiteMissing,
  promptBillConfirmation,
  closeBillConfirmModal,
  executeBillAndProceedToExcel,
  toggleTorch,
  showQualityAlertModal,
  retryCaptureFromAlert,
  turnOnTorchAndRetake,
  bypassQualityAlert,
  eraseActiveRecord,
  syncSupabaseCloud,
  renderRecords,
  setRecordsFilter,
  filterRecords,
  exportExcel,
  exportAdultExcel,
  exportPaediatricExcel,
  exportCampExcel,
  openCampRecords,
  scanForCamp,
  deleteCampCard,
  onRecordsOrgChange,
  downloadActiveOrgExcel,
  executeExport,
  toggleExcelFullscreen,
  switchExcelSheetTab,
  renderExcelPreview,
  filterExcelPreview,
  onExportFilterChanged,
  showAllCampsInExcel,
  renderAnalytics,
  onAnalyticsCampChanged,
  downloadAnalyticsReport,
  checkDuplicatePatient,
  openNewCampModal,
  closeNewCampModal,
  saveNewCamp,
  renderSettings,
  refreshAdminBilling,
  toggleEditDoctorProfile,
  saveDoctorProfile,
  openTeamManagementModal,
  closeTeamManagementModal,
  renderCampJoinCodesList,
  rotateCampJoinCode,
  copyTextValue,
  toggleWorkspaceJoinDrawer,
  openNotificationsModal,
  closeNotificationsModal,
  loadAdminNotifications,
  loadWorkerActivity,
  loadTeamMembers,
  loadPendingMemberships,
  reviewPendingMembership,
  loadCommunityInvites,
  revokeCommunityInviteAction,
  sendTeamInvite,
  rotateTeamWorkspaceCode,
  revokeTeamMember,
  resetDemoData,
  toggleTheme,
  initTheme,
  isDemoMode,
  isServerDemoMode,
  isDemoSheetAllowed,
  applyDemoModeUI,
  takePhotoWithCamera,
  uploadFromGallery,
  checkSecureContext,
  finishSplash: () => {
    const landing = document.getElementById('landing');
    if (landing) {
      document.querySelectorAll('.scr').forEach(s => {
        s.classList.toggle('on', s.id === 'landing');
      });
    }
    go('landing');
  },
  showOfflineQueueStatus,
};

// Initial App Boot Sequence
function initApp() {
  initTheme();
  checkSecureContext();
  applyDemoModeUI();

  // Load server status & demo mode flag (/api/status is public)
  api.getStatus().then(status => {
    if (status && typeof status.demo_mode === 'boolean') {
      window.SERVER_DEMO_MODE = status.demo_mode;
      applyDemoModeUI();
    }
  }).catch(() => { });

  // Load server quality configuration (/api/config/quality is the sole source of truth)
  api.getQualityConfig().then(cfg => {
    window.QUALITY_CONFIG = cfg;
  }).catch(() => {
    window.QUALITY_CONFIG = DEFAULT_QUALITY_FALLBACK;
  });

  updateDoctorDisplays();
  // Don't call renderHome() on init - stay on landing page
  // renderHome() will be called after successful login
  initPinBoxes();
  resetSessionIdleTimer();

  // ── Phase 4: Encrypted Offline Queue + ServiceWorker ────────────────────
  (async () => {
    try {
      const { supported, queueLength } = await offlineQueue.init((evt) => {
        // Update badge on every queue event
        offlineQueue.length().then((n) => {
          state.offlineQueueLength = n;
          _updateOfflineBadge(n);
        });
        if (evt.type === 'synced') {
          toast(`✅ Queued scan #${evt.id} synced to server.`);
        } else if (evt.type === 'drain_complete' && evt.synced > 0) {
          toast(`📡 ${evt.synced} offline scan(s) uploaded successfully.`);
        } else if (evt.type === 'auth_required') {
          toast('🔒 Authentication required to sync offline scans. Please sign in.', 'warning');
        } else if (evt.type === 'permission_error') {
          toast(`🚫 Queued scan #${evt.id}: Permission denied. Retained in queue.`, 'error');
        } else if (evt.type === 'validation_error') {
          toast(`⚠️ Queued scan #${evt.id}: Validation check failed. Retained in queue.`, 'warning');
        } else if (evt.type === 'client_error') {
          toast(`⚠️ Queued scan #${evt.id}: Client error (${evt.status}). Retained in queue.`, 'warning');
        } else if (evt.type === 'expired') {
          toast(`⏱ Queued scan #${evt.id} expired (> 48 h) and was purged.`, 'warning');
        } else if (evt.type === 'permanent_error') {
          toast(`⚠️ Queued scan #${evt.id} needs attention. Retained in queue.`, 'warning');
        }
      });

      if (supported) {
        state.offlineQueueLength = queueLength;
        _updateOfflineBadge(queueLength);
        // Register SW and wire drain to full extract + saveRecord flow
        await registerOfflineSupport(
          (p1, p2, hdrs, meta) => syncQueuedOfflineScan(p1, p2, hdrs, meta)
        );
        // Drain immediately if we're online and have pending scans
        if (navigator.onLine && queueLength > 0) {
          offlineQueue.drain((p1, p2, hdrs, meta) => syncQueuedOfflineScan(p1, p2, hdrs, meta));
        }
      }
    } catch (err) {
      console.warn('[OfflineQueue] Init error:', err);
    }
  })();

  // Network status banner
  function _updateNetworkBanner() {
    const online = navigator.onLine;
    let banner = document.getElementById('offline-network-banner');
    if (!online) {
      if (!banner) {
        banner = document.createElement('div');
        banner.id = 'offline-network-banner';
        banner.setAttribute('role', 'alert');
        banner.style.cssText = [
          'position:fixed;bottom:0;left:0;right:0;z-index:9999',
          'background:linear-gradient(90deg,#1e293b,#0f172a)',
          'color:#f8fafc;padding:10px 18px;display:flex;align-items:center;gap:10px',
          'font-size:13px;font-weight:600;letter-spacing:.01em;box-shadow:0 -2px 12px rgba(0,0,0,.4)',
          'border-top:2px solid #f59e0b',
        ].join(';');
        banner.innerHTML = `
          <span style="font-size:18px">📵</span>
          <span>You are offline. Scans will be <strong>encrypted &amp; queued</strong> and synced when connectivity returns.</span>
          <span id="offline-queue-badge" style="margin-left:auto;background:#f59e0b;color:#0f172a;border-radius:20px;padding:2px 10px;font-size:12px;font-weight:700"></span>`;
        document.body.appendChild(banner);
      }
    } else if (banner) {
      banner.remove();
    }
  }
  window.addEventListener('online', _updateNetworkBanner);
  window.addEventListener('offline', _updateNetworkBanner);
  _updateNetworkBanner();
  // ── End Phase 4 ──────────────────────────────────────────────────────────


  const finishSplash = () => {
    console.log('[I2I] Finishing splash, navigating to landing');
    if (state.currentScreen !== 'reset-password' && !state.recoveryAccessToken) {
      go('landing');
    }
  };
  window.finishSplash = finishSplash;
  window.__docScannerFinishSplash = finishSplash;

  const isJwtExpired = (_token) => {
    // Session expiration disabled for now
    return false;
  };

  // Navigate to landing, home, or preserve reset-password based on auth status
  const hasAuthToken = localStorage.getItem('auth_token');
  const tokenExpired = hasAuthToken && isJwtExpired(hasAuthToken);
  console.log('[I2I] InitApp complete, current screen:', state.currentScreen, 'hasAuthToken:', !!hasAuthToken);
  if (state.currentScreen === 'reset-password' || state.recoveryAccessToken) {
    console.log('[I2I] Preserving active password reset screen during boot sequence');
  } else if (hasAuthToken && !tokenExpired) {
    // Navigate immediately to home so page reload never flashes or gets stuck on #landing
    go('home');
    if (typeof navigator !== 'undefined' && navigator.onLine !== false && typeof api.getMe === 'function') {
      api.getMe().then((me) => {
        if (me && (me.user_id || me.role)) {
          if (me.role) {
            const r = String(me.role).toLowerCase().trim();
            const isAdminSession = state.role === 'doctor' || state.userRole === 'community_admin' || localStorage.getItem('clinic_community_role') === 'community_admin';
            if (r === 'community_admin' || r === 'admin' || r === 'doctor') {
              if (state.userRole !== 'community_admin') {
                state.userRole = 'community_admin';
                localStorage.setItem('clinic_community_role', 'community_admin');
                if (state.currentScreen === 'home' && typeof renderHome === 'function') renderHome();
              }
            } else if (r === 'worker' && !isAdminSession) {
              if (state.userRole !== 'worker') {
                state.userRole = 'worker';
                localStorage.setItem('clinic_community_role', 'worker');
                if (state.currentScreen === 'home' && typeof renderHome === 'function') renderHome();
              }
            }
          }
          if (me.active_community_id) {
            const storedComm = localStorage.getItem('clinic_community_id');
            const isLegacySlug = !storedComm || /^(comm_default|comm_main_hub|org_default|comm_demo)$/i.test(storedComm);
            if (isLegacySlug) {
              localStorage.setItem('clinic_community_id', me.active_community_id);
              state.activeCommunity = { id: me.active_community_id, community_id: me.active_community_id };
              if (typeof renderHome === 'function') renderHome();
            }
          }
        }
      }).catch((err) => {
        const status = err && err.status;
        const msg = String((err && err.message) || '');
        if (status === 401 || /unauthorized|token_expired|invalid_token/i.test(msg)) {
          localStorage.removeItem('auth_token');
          localStorage.removeItem('supabase_access_token');
          localStorage.removeItem('refresh_token');
          go('login');
        }
      });
    }
  } else if (hasAuthToken && tokenExpired) {
    const hasRefresh = Boolean(localStorage.getItem('refresh_token'));
    if (hasRefresh) {
      refreshAuthSession().then((freshToken) => {
        if (freshToken && !isJwtExpired(freshToken)) {
          go('home');
        } else {
          localStorage.removeItem('auth_token');
          localStorage.removeItem('supabase_access_token');
          localStorage.removeItem('refresh_token');
          go('login');
        }
      }).catch(() => {
        localStorage.removeItem('auth_token');
        localStorage.removeItem('supabase_access_token');
        localStorage.removeItem('refresh_token');
        go('login');
      });
    } else {
      localStorage.removeItem('auth_token');
      localStorage.removeItem('supabase_access_token');
      go('login');
    }
  } else {
    go('landing');
  }

  // Notify React Native wrapper that WebView is fully ready to receive deep links
  if (window.ReactNativeWebView && typeof window.ReactNativeWebView.postMessage === 'function') {
    try {
      window.ReactNativeWebView.postMessage(JSON.stringify({ type: 'WEBVIEW_READY' }));
    } catch (_) { }
  }

  // Check if initial page URL has callback tokens / errors (e.g. browser callback)
  if (window.location && (window.location.hash || window.location.search)) {
    const href = window.location.href;
    if (href.includes('access_token=') || href.includes('error=') || href.includes('type=recovery') || href.includes('type=signup')) {
      handleAuthDeepLink(href);
      try {
        window.history.replaceState(null, '', window.location.pathname);
      } catch (_) { }
    }
  }
}

// Boot sequence: play intro before application init
const playIntro = (cb) => {
  if (typeof Intro !== 'undefined' && Intro.play) {
    Intro.play({ base: 'intro/', once: 'session' }).then(cb).catch(cb);
  } else {
    cb();
  }
};

function startApp() {
  initApp();
}

function bootApplication() {
  playIntro(startApp);
}

// Run boot sequence reliably
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootApplication);
} else {
  bootApplication();
}


// --- Unified AI Pipeline Settings Modal Controller ---
window.openAISettingsModal = async function () {
  const modal = document.getElementById('ai-settings-modal');
  if (!modal) return;
  modal.style.display = 'flex';
  const input = document.getElementById('modal-ai-api-key');
  const storedKey = localStorage.getItem('i2i_ai_api_key') || '';
  if (input) {
    input.value = storedKey;
  }
  window.updateAIKeyDetection(storedKey);
  try {
    const status = await api.getAIStatus();
    if (status && status.unified_pipeline) {
      if (!storedKey) {
        const provEl = document.getElementById('modal-ai-active-provider');
        if (provEl) provEl.textContent = `${status.provider_name} (Server .env)`;
        const pModel = document.getElementById('modal-ai-primary-model');
        if (pModel) pModel.textContent = status.primary_model || '-';
        const fbModel = document.getElementById('modal-ai-fallback-model');
        if (fbModel) fbModel.textContent = status.fallback_model || '-';
      }
    }
  } catch (e) {
    console.warn("Could not fetch /api/ai/status:", e);
  }
};

window.closeAISettingsModal = function () {
  const modal = document.getElementById('ai-settings-modal');
  if (modal) modal.style.display = 'none';
};

window.updateAIKeyDetection = function (keyVal) {
  const k = (keyVal || '').trim();
  const dot = document.getElementById('modal-ai-detect-dot');
  const label = document.getElementById('modal-ai-detect-label');
  const provEl = document.getElementById('modal-ai-active-provider');
  const pModel = document.getElementById('modal-ai-primary-model');
  const fbModel = document.getElementById('modal-ai-fallback-model');

  if (!k) {
    if (dot) dot.style.background = '#94a3b8';
    if (label) label.textContent = 'Auto-detect ready: Paste any supported AI key';
    if (provEl) provEl.textContent = 'Using Server Default (.env)';
    if (pModel) pModel.textContent = '-';
    if (fbModel) fbModel.textContent = '-';
    return;
  }

  let provider = 'unknown';
  let provName = 'Unknown Provider';
  let primaryModel = '-';
  let fallbackModel = '-';

  if (k.startsWith('sk-ant-')) {
    provider = 'anthropic';
    provName = 'Anthropic Claude (Auto-detected)';
    primaryModel = 'claude-3-5-sonnet-20241022';
    fallbackModel = 'claude-3-5-sonnet-20241022';
  } else {
    provName = 'Custom Key (Anthropic Claude)';
  }

  if (dot) dot.style.background = provider !== 'unknown' ? '#10B981' : '#F59E0B';
  if (label) label.textContent = provider !== 'unknown' ? `Valid format recognized: ${provName}` : 'Custom key format entered';
  if (provEl) provEl.textContent = provName;
  if (pModel) pModel.textContent = primaryModel;
  if (fbModel) fbModel.textContent = fallbackModel;
};

window.saveAISettings = function () {
  const input = document.getElementById('modal-ai-api-key');
  const k = input ? input.value.trim() : '';
  if (k) {
    localStorage.setItem('i2i_ai_api_key', k);
    toast('AI API key activated for all future extractions! ⚡');
  } else {
    localStorage.removeItem('i2i_ai_api_key');
  }
  window.closeAISettingsModal();
};

window.reconcileHeldReservation = async function (reservationId, decision) {
  try {
    const commId = (state.activeCommunity && state.activeCommunity.id) || (state.user && state.user.org_id) || 'org_default';
    await api.reconcileReservation({ reservation_id: reservationId, community_id: commId, decision });
    toast('Reservation reconciled.');
    if (typeof renderSettings === 'function') await renderSettings();
  } catch (e) {
    toast('Reconciliation failed: ' + (e.message || 'error'), true);
  }
};

window.clearAISettings = function () {
  localStorage.removeItem('i2i_ai_api_key');
  localStorage.removeItem('i2i_ai_provider');
  localStorage.removeItem('i2i_ai_model');
  const input = document.getElementById('modal-ai-api-key');
  if (input) input.value = '';
  window.updateAIKeyDetection('');
  toast('Reset to default server environment keys (.env)');
  window.closeAISettingsModal();
};


