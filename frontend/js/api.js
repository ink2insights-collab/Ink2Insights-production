/**
 * API Service for Doc Scanner - Minimal Clinic Demo MVP.
 * Handles all HTTP communications with the Flask backend.
 * Offline-capable: extractPages() enqueues encrypted blobs when offline.
 */

import { offlineQueue, registerOfflineSupport } from './offline-queue.js';
export { offlineQueue, registerOfflineSupport };

const API_BASE = (window.location.origin && window.location.origin.startsWith('http'))
  ? ''
  : (window.location?.port === '5000' ? 'http://localhost:5000' : 'http://localhost:5001');

async function request(path, options = {}) {
  const url = `${API_BASE}${path}`;
  const opts = { ...options };
  const headers = opts.headers ? { ...opts.headers } : {};

  // Supabase / JWT Auth Token Header
  const authToken = localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token');
  if (authToken && !headers['Authorization']) {
    headers['Authorization'] = `Bearer ${authToken.trim()}`;
  }

  const customKey = localStorage.getItem('i2i_ai_api_key');
  if (customKey && !headers['X-AI-API-Key']) {
    headers['X-AI-API-Key'] = customKey.trim();
  }
  const customProvider = localStorage.getItem('i2i_ai_provider');
  if (customProvider && !headers['X-AI-Provider']) {
    headers['X-AI-Provider'] = customProvider.trim();
  }
  const customModel = localStorage.getItem('i2i_ai_model');
  if (customModel && !headers['X-AI-Model']) {
    headers['X-AI-Model'] = customModel.trim();
  }
  opts.headers = headers;
  try {
    const res = await fetch(url, opts);
    const contentType = res.headers.get('content-type') || '';
    let data;
    if (contentType.includes('application/json')) {
      data = await res.json();
    } else {
      data = await res.text();
    }
    
    if (!res.ok) {
      if (
        res.status === 401 &&
        !opts._retried &&
        !path.startsWith('/api/auth/refresh') &&
        !path.startsWith('/api/auth/login') &&
        localStorage.getItem('refresh_token')
      ) {
        const newToken = await refreshAuthSession();
        if (newToken) {
          return request(path, { ...options, _retried: true, headers: { ...(options.headers || {}), Authorization: `Bearer ${newToken}` } });
        }
      }
      if (res.status === 401) {
        // Return to login screen on 401 Unauthorized
        // BUT: Don't redirect if we're on landing page (unauthenticated is expected there)
        localStorage.removeItem('auth_token');
        localStorage.removeItem('supabase_access_token');
        
        // Only redirect to login if we're NOT on landing or splash screens
        if (window.app && typeof window.app.go === 'function') {
          const currentScreen = window.app.state?.currentScreen || '';
          if (currentScreen !== 'landing' && currentScreen !== 'splash' && currentScreen !== 'login') {
            window.app.go('login');
          }
        }
      }
      const method = String(opts.method || 'GET').toUpperCase();
      if (res.status === 503 && data && data.code === 'SUPABASE_UNAVAILABLE') {
        if (method === 'GET' && !opts._sbRetried) {
          await new Promise((r) => setTimeout(r, 450));
          return request(path, { ...options, _sbRetried: true });
        }
        if (window.app && typeof window.app.toast === 'function') {
          window.app.toast(data.error || 'Supabase Cloud is currently unavailable.', true);
        }
      }
      const errMsg = (data && data.error) ? data.error : `Request failed (${res.status})`;
      const errorObj = new Error(errMsg);
      errorObj.status = res.status;
      errorObj.data = data;
      throw errorObj;
    }
    return data;
  } catch (err) {
    if (err.message && err.message.includes('Failed to fetch')) {
      const isLocal = !window.location.origin || !window.location.origin.startsWith('http') || /localhost|127\.0\.0\.1/.test(window.location.origin);
      throw new Error(
        isLocal
          ? 'Could not connect to Doc Scanner server. Please ensure the backend is running on port 5000/5001.'
          : 'Connection lost or server timed out. Please check your internet connection and try again.'
      );
    }
    throw err;
  }
}

// Cache for blob URLs to avoid redundant network requests
const blobUrlCache = new Map();

/**
 * Rule 10.3: Authenticated file loader for <img> tags and document previews.
 * Fetches private files with Authorization header and resolves to a browser blob URL.
 */
export async function getFileBlobUrl(urlOrPath) {
  if (!urlOrPath) return '';
  if (urlOrPath.startsWith('data:') || urlOrPath.startsWith('blob:')) {
    return urlOrPath;
  }
  if (blobUrlCache.has(urlOrPath)) {
    return blobUrlCache.get(urlOrPath);
  }

  const targetUrl = urlOrPath.startsWith('http') ? urlOrPath : `${API_BASE}${urlOrPath}`;
  const authToken = localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token');
  const headers = {};
  if (authToken) {
    headers['Authorization'] = `Bearer ${authToken.trim()}`;
  }

  try {
    const res = await fetch(targetUrl, { headers });
    if (!res.ok) {
      return urlOrPath;
    }
    const blob = await res.blob();
    const objectUrl = URL.createObjectURL(blob);
    blobUrlCache.set(urlOrPath, objectUrl);
    return objectUrl;
  } catch (err) {
    console.warn('Could not load file via authenticated blob:', err);
    return urlOrPath;
  }
}

// Automatic token refresh helper (Rule 0.4) — deduplicated across concurrent 401s
let _refreshInFlight = null;

export async function refreshAuthSession() {
  if (_refreshInFlight) return _refreshInFlight;
  const currentToken = localStorage.getItem('auth_token');
  const refreshToken = localStorage.getItem('refresh_token');
  if (!refreshToken) return null;

  _refreshInFlight = (async () => {
    try {
      const res = await fetch(`${API_BASE}/api/auth/refresh`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(currentToken ? { 'Authorization': `Bearer ${currentToken.trim()}` } : {})
        },
        body: JSON.stringify({ refresh_token: refreshToken })
      });
      if (res.ok) {
        const data = await res.json();
        if (data && data.access_token) {
          localStorage.setItem('auth_token', data.access_token);
          if (data.refresh_token) {
            localStorage.setItem('refresh_token', data.refresh_token);
          }
          // Propagate refreshed token to active Realtime connection
          if (typeof window !== 'undefined' && window.realtimeManager && typeof window.realtimeManager.setAuth === 'function') {
            window.realtimeManager.setAuth(data.access_token);
          } else if (typeof window !== 'undefined' && window.supabaseClient?.realtime?.setAuth) {
            window.supabaseClient.realtime.setAuth(data.access_token).catch(() => {});
          }
          return data.access_token;
        }
      }
      return null;
    } catch (e) {
      console.warn('Backend session refresh error:', e);
      return null;
    } finally {
      _refreshInFlight = null;
    }
  })();

  return _refreshInFlight;
}

// Refresh token periodically (every 10 minutes) only when a refresh_token is active
if (typeof window !== 'undefined') {
  setInterval(() => {
    if (localStorage.getItem('refresh_token')) refreshAuthSession();
  }, 10 * 60 * 1000);
}

// In-flight GET deduplication + short /api/status cache to avoid duplicate network bursts
const _inflightGets = new Map();
let _statusCache = { ts: 0, data: null };

function _dedupeGet(key, fetcher) {
  if (_inflightGets.has(key)) {
    return _inflightGets.get(key);
  }
  const p = Promise.resolve().then(fetcher).finally(() => {
    if (_inflightGets.get(key) === p) {
      _inflightGets.delete(key);
    }
  });
  _inflightGets.set(key, p);
  return p;
}

export const api = {
  refreshAuthSession,
  clearReadCaches() {
    _statusCache = { ts: 0, data: null };
    _inflightGets.clear();
    for (const url of blobUrlCache.values()) {
      if (typeof url === 'string' && url.startsWith('blob:')) {
        try { URL.revokeObjectURL(url); } catch (_) { }
      }
    }
    blobUrlCache.clear();
  },

  async getStatus({ force = false, includeStats = false } = {}) {
    const now = Date.now();
    if (!force && !includeStats && _statusCache.data && (now - _statusCache.ts) < 15000) {
      return _statusCache.data;
    }
    const qs = includeStats ? '' : '?include_stats=0';
    return _dedupeGet(`/api/status${qs}`, async () => {
      const data = await request(`/api/status${qs}`);
      if (!includeStats && data) {
        _statusCache = { ts: Date.now(), data };
      }
      return data;
    });
  },

  async getMe() {
    return _dedupeGet('/api/auth/me', () => request('/api/auth/me'));
  },

  async getRealtimeConfig() {
    return request('/api/config/realtime');
  },

  async getCampLiveEvents(campId, sinceId = 0) {
    const q = sinceId > 0 ? `?since_id=${sinceId}` : '';
    return request(`/api/camps/${encodeURIComponent(campId)}/live-events${q}`);
  },

  async getQualityConfig() {
    return request('/api/config/quality');
  },

  async checkQuality(imageBlob) {
    const formData = new FormData();
    formData.append('image', imageBlob);
    return request('/api/quality-check', {
      method: 'POST',
      body: formData
    });
  },

  async getStats(communityId = null) {
    const commId = communityId || (typeof localStorage !== 'undefined' ? localStorage.getItem('clinic_community_id') : null);
    const qs = commId ? `?community_id=${encodeURIComponent(commId)}` : '';
    const path = `/api/stats${qs}`;
    return _dedupeGet(path, () => request(path));
  },

  /**
   * getDashboard — single-request aggregate that returns camps + stats + records
   * in one Render→Supabase trip (backend fires camps & records in parallel).
   * Dramatically reduces cold-start latency vs 4 separate API calls.
   */
  async getDashboard(limit = 100) {
    const path = `/api/dashboard?limit=${limit}`;
    return _dedupeGet(path, () => request(path));
  },

  async login(payload) {
    return request('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async workerJoin(campCode, workerName = '', password = '') {
    const payload = { camp_code: campCode, worker_name: workerName };
    if (password) payload.password = password;
    return request('/api/auth/worker-join', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async workerPasswordLogin(workerName, password) {
    return request('/api/auth/worker-login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ worker_name: workerName, password })
    });
  },

  async workerSetPassword(password) {
    return request('/api/auth/worker-set-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password })
    });
  },

  async signup(payload) {
    return request('/api/auth/signup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async forgotPassword(email) {
    return request('/api/auth/forgot-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email })
    });
  },

  async resetPassword(token, newPassword) {
    return request('/api/auth/reset-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, new_password: newPassword })
    });
  },

  async loginDemo() {
    return request('/api/auth/demo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    });
  },

  async verifyCommunity(code) {
    return request('/api/community/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code })
    });
  },

  async verifyInviteToken(code) {
    return request('/api/community/verify-invite', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code })
    });
  },

  async previewInvite(code) {
    return request('/api/community/invites/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code })
    });
  },

  async acceptInvite(code) {
    return request('/api/community/invites/accept', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code })
    });
  },

  async declineInvite(code) {
    return request('/api/community/invites/decline', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code })
    });
  },

  async createCommunity(data) {
    return request('/api/community/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
  },

  async getCommunities() {
    return request('/api/communities');
  },

  async rotateCampCode(campId) {
    return request(`/api/camps/${encodeURIComponent(campId)}/rotate-code`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    });
  },

  async getCommunityMemberships(status = null) {
    const qs = status ? `?status=${encodeURIComponent(status)}` : '';
    return request(`/api/community/memberships${qs}`);
  },

  async createCommunityInvite(data) {
    return request('/api/community/invites', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
  },

  async listCommunityInvites(communityId = null) {
    const qs = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    return request(`/api/community/invites${qs}`);
  },

  async revokeCommunityInvite(inviteId) {
    return request(`/api/community/invites/${encodeURIComponent(inviteId)}`, {
      method: 'DELETE'
    });
  },

  async listPendingMemberships(communityId = null) {
    const qs = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    return request(`/api/community/memberships/pending${qs}`);
  },

  async reviewMembership(membershipId, decision, reason = null) {
    const payload = { decision };
    if (reason) payload.reason = reason;
    return request(`/api/community/memberships/${encodeURIComponent(membershipId)}/review`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async approveMembership(membershipId) {
    return this.reviewMembership(membershipId, 'approve');
  },

  async rejectMembership(membershipId, reason = null) {
    return this.reviewMembership(membershipId, 'reject', reason);
  },

  async getCamps() {
    return _dedupeGet('/api/camps', () => request('/api/camps'));
  },

  async createCamp(name, expectedRecords = 100, dateStr = 'Today', location = 'Chennai Health Camp', targetGroup = 'paediatric') {
    return request('/api/camps', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, expected_records: expectedRecords, date_str: dateStr, location, target_group: targetGroup })
    });
  },

  async joinCamp(campCode) {
    return request('/api/camps/join', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ camp_code: campCode })
    });
  },

  async archiveCamp(campId, isArchived = true) {
    return request(`/api/camps/${encodeURIComponent(campId)}/archive`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ is_archived: isArchived })
    });
  },

  async deleteCamp(campId) {
    return request(`/api/camps/${encodeURIComponent(campId)}`, {
      method: 'DELETE'
    });
  },

  async getStudents(query = null, communityId = null) {
    const params = new URLSearchParams();
    if (query) params.append('q', query);
    if (communityId) params.append('community_id', communityId);
    const qs = params.toString() ? `?${params.toString()}` : '';
    return request(`/api/students${qs}`);
  },

  async createStudent(studentData) {
    return request('/api/students', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(studentData)
    });
  },

  async getStudent(studentId) {
    return request(`/api/students/${encodeURIComponent(studentId)}`);
  },

  async updateStudent(studentId, data) {
    return request(`/api/students/${encodeURIComponent(studentId)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
  },

  async createScreeningEvent(campId, studentId, classAndSection = '') {
    return request('/api/screening-events', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ camp_id: campId, student_id: studentId, class_and_section: classAndSection })
    });
  },

  async getRecords(campId = null, statusOrOpts = null, extraOpts = null) {
    const params = new URLSearchParams();
    if (campId) params.append('camp_id', campId);
    let status = null;
    let opts = extraOpts;
    if (statusOrOpts && typeof statusOrOpts === 'object') {
      opts = statusOrOpts;
    } else if (typeof statusOrOpts === 'string' && statusOrOpts.trim()) {
      status = statusOrOpts.trim();
    }
    if (status) params.append('status', status);
    if (opts && opts.limit) params.append('limit', String(opts.limit));
    if (opts && opts.page) params.append('page', String(opts.page));
    const qs = params.toString() ? `?${params.toString()}` : '';
    return request(`/api/records${qs}`);
  },

  async getRecord(recordId) {
    return request(`/api/records/${encodeURIComponent(recordId)}`);
  },

  async extractPages(page1Blob, page2Blob, campId = null, qualityBypassed = false, templateIds = null, requestId = null, recordId = null) {
    // ── Offline path: encrypt + enqueue ────────────────────────────────────
    if (!navigator.onLine) {
      const apiHeaders = {};
      const customKey = localStorage.getItem('i2i_ai_api_key');
      if (customKey) apiHeaders['X-AI-API-Key'] = customKey.trim();
      const customProvider = localStorage.getItem('i2i_ai_provider');
      if (customProvider) apiHeaders['X-AI-Provider'] = customProvider.trim();
      const customModel = localStorage.getItem('i2i_ai_model');
      if (customModel) apiHeaders['X-AI-Model'] = customModel.trim();
      if (qualityBypassed) apiHeaders['X-Quality-Bypassed'] = '1';
      if (requestId) apiHeaders['X-Request-ID'] = requestId;

      const id = await offlineQueue.enqueue(page1Blob, page2Blob, { campId, apiHeaders, templateIds });
      const queueLength = await offlineQueue.length();
      // Return a sentinel so callers can distinguish queued from real response
      return {
        _offline_queued: true,
        queue_id: id,
        queue_length: queueLength,
        message: `📵 No network — scan saved to encrypted offline queue (#${id}). Will sync automatically when connectivity is restored.`,
      };
    }

    // ── Online path: normal upload ──────────────────────────────────────────
    const formData = new FormData();
    formData.append('page1', page1Blob, 'page1.jpg');
    formData.append('page2', page2Blob, 'page2.jpg');
    if (campId) formData.append('camp_id', campId);
    if (recordId) formData.append('record_id', recordId);
    if (qualityBypassed) formData.append('quality_bypassed', '1');
    if (templateIds) {
      const tIds = Array.isArray(templateIds) ? templateIds.join(',') : templateIds;
      formData.append('template_ids', tIds);
    }

    const extractHeaders = qualityBypassed ? { 'X-Quality-Bypassed': '1' } : {};
    if (requestId) extractHeaders['X-Request-ID'] = requestId;

    const initialRes = await request('/api/extract?async=1', {
      method: 'POST',
      body: formData,
      headers: extractHeaders
    });

    if (initialRes && initialRes.async && initialRes.job_id) {
      const deadline = Date.now() + 120000;
      let transientPollErrors = 0;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 1000));
        let job;
        try {
          job = await request(`/api/extract/jobs/${encodeURIComponent(initialRes.job_id)}`);
          transientPollErrors = 0;
        } catch (pollErr) {
          if (pollErr && pollErr.status === 404) {
            throw pollErr;
          }
          transientPollErrors += 1;
          if (transientPollErrors >= 3) {
            throw pollErr;
          }
          continue;
        }
        if (job && job.status === 'completed' && job.result) {
          return job.result;
        }
        if (job && job.status === 'failed') {
          const errPayload = job.result || {};
          const errObj = new Error(errPayload.error || errPayload.message || 'AI extraction failed.');
          errObj.status = job.http_status || 422;
          errObj.data = errPayload;
          throw errObj;
        }
      }
      throw new Error('AI extraction timed out while waiting for server processing.');
    }

    return initialRes;
  },

  /**
   * Direct extract function for internal queue-drain usage.
   * Always makes the live HTTP call (no offline check).
   */
  async extractPagesDirect(page1Blob, page2Blob, extraHeaders = {}, meta = {}) {
    const formData = new FormData();
    formData.append('page1', page1Blob, 'page1.jpg');
    formData.append('page2', page2Blob, 'page2.jpg');
    formData.append('quality_bypassed', '1');
    if (meta && meta.campId) formData.append('camp_id', meta.campId);
    if (meta && meta.templateIds) {
      const tIds = Array.isArray(meta.templateIds) ? meta.templateIds.join(',') : meta.templateIds;
      formData.append('template_ids', tIds);
    }
    return request('/api/extract', {
      method: 'POST',
      body: formData,
      headers: { 'X-Quality-Bypassed': '1', ...extraHeaders },
    });
  },

  async saveRecord(recordData, requestId = null) {
    const headers = { 'Content-Type': 'application/json' };
    if (requestId) headers['X-Request-ID'] = requestId;
    const res = await request('/api/records', {
      method: 'POST',
      headers,
      body: JSON.stringify(recordData)
    });
    if (window.realtimeManager && typeof window.realtimeManager.broadcastCampUpdate === 'function') {
      window.realtimeManager.broadcastCampUpdate('INTAKE_COMPLETED', recordData?.camp_id, recordData?.community_id);
    }
    return res;
  },

  async getHeldReservations(communityId = null) {
    const q = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    return request(`/api/admin/held-reservations${q}`);
  },

  async reconcileReservation(payload) {
    return request('/api/admin/reconcile-reservation', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload || {})
    });
  },

  async reviewRecord(recordId, updateData, reviewer = 'Camp Admin') {
    const res = await request(`/api/records/${encodeURIComponent(recordId)}/review`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...updateData, reviewed_by: reviewer })
    });
    if (window.realtimeManager && typeof window.realtimeManager.broadcastCampUpdate === 'function') {
      window.realtimeManager.broadcastCampUpdate('RECORD_APPROVED');
    }
    return res;
  },

  async clearAllData() {
    return request('/api/clear-data', {
      method: 'POST'
    });
  },

  async resetDemoData() {
    return this.clearAllData();
  },

  async getCampAnalytics(campId = null) {
    const qs = campId ? `?camp_id=${encodeURIComponent(campId)}` : '';
    return request(`/api/analytics${qs}`);
  },

  async eraseRecord(recordId) {
    return request(`/api/records/${encodeURIComponent(recordId)}/erase`, {
      method: 'POST'
    });
  },

  async getDoctorProfile(doctorId = null) {
    const qs = doctorId ? `?doctor_id=${encodeURIComponent(doctorId)}` : '';
    return request(`/api/doctor/profile${qs}`);
  },

  async updateDoctorProfile(payload) {
    return request('/api/doctor/profile', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async getCommunityMembers(communityId = null) {
    const qs = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    return request(`/api/community/members${qs}`);
  },

  async getWorkerActivity(communityId = null) {
    const qs = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    return request(`/api/community/worker-activity${qs}`);
  },

  async getCommunityNotifications(communityId = null) {
    const qs = communityId ? `?community_id=${encodeURIComponent(communityId)}` : '';
    const path = `/api/community/notifications${qs}`;
    return _dedupeGet(path, () => request(path));
  },

  async inviteDoctorToCommunity(email, role = 'worker', expiresHours = 72) {
    return request('/api/community/invite', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, role, expires_hours: expiresHours })
    });
  },

  async rotateCommunityCode(communityId, newCode = null) {
    return request('/api/community/rotate-code', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ community_id: communityId, new_code: newCode })
    });
  },

  async revokeCommunityMember(communityId, doctorId) {
    return request('/api/community/members/revoke', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ community_id: communityId, doctor_id: doctorId })
    });
  },

  async calculatePaediatricScreening(payload) {
    return request('/api/paediatric/screen', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  },

  async checkDuplicate(campId, personName, phone = '', excludeId = null) {
    return request('/api/records/check-duplicate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        camp_id: campId,
        person_name: personName,
        phone,
        exclude_id: excludeId
      })
    });
  },

  async syncSupabase() {
    return request('/api/sync/supabase', {
      method: 'POST'
    });
  },

  async getAdminBilling() {
    return request('/api/admin/billing');
  },

  async lockRecord(recordId, doctorName = 'Camp Admin') {
    return request(`/api/records/${encodeURIComponent(recordId)}/lock`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ doctor_name: doctorName })
    });
  },

  async unlockRecord(recordId, doctorName = 'Camp Admin') {
    return request(`/api/records/${encodeURIComponent(recordId)}/unlock`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ doctor_name: doctorName })
    });
  },

  async approveRecord(recordId, approvedBy = 'Camp Admin', recordUpdates = null) {
    const payload = { approved_by: approvedBy };
    if (recordUpdates && typeof recordUpdates === 'object') {
      Object.assign(payload, recordUpdates);
    }
    const res = await request(`/api/records/${encodeURIComponent(recordId)}/approve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (window.realtimeManager && typeof window.realtimeManager.broadcastCampUpdate === 'function') {
      window.realtimeManager.broadcastCampUpdate('RECORD_APPROVED');
    }
    return res;
  },

  async getUsage() {
    return request('/api/usage', {
      headers: { 'X-Admin-Key': 'admin_secret_key' }
    });
  },

  async getUsageLedger(page = 1, limit = 50) {
    return request(`/api/usage/ledger?page=${page}&limit=${limit}`, {
      headers: { 'X-Admin-Key': 'admin_secret_key' }
    });
  },

  async setAiPause(orgId = null, paused = true) {
    return request('/api/admin/ai-pause', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': 'admin_secret_key' },
      body: JSON.stringify({ org_id: orgId, paused })
    });
  },

  async cleanupExpiredReservations(expiryDays = 7) {
    return request('/api/admin/cleanup-expired-reservations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Admin-Key': 'admin_secret_key' },
      body: JSON.stringify({ expiry_days: expiryDays })
    });
  },

  getAuthToken() {
    return (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
  },

  getExportUrl(campId = null, onlyReviewed = false, format = 'xlsx', formType = null) {
    const params = new URLSearchParams();
    if (campId) params.append('camp_id', campId);
    if (onlyReviewed) params.append('only_reviewed', 'true');
    if (formType) params.append('type', formType);
    params.append('format', format);
    const token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
    if (token) params.append('token', token);
    const qs = params.toString() ? `?${params.toString()}` : '';
    return `${API_BASE}/api/export${qs}`;
  },

  getAdultExportUrl(campId = null, onlyReviewed = false) {
    const params = new URLSearchParams();
    if (campId) params.append('camp_id', campId);
    if (onlyReviewed) params.append('only_reviewed', 'true');
    const token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
    if (token) params.append('token', token);
    const qs = params.toString() ? `?${params.toString()}` : '';
    return `${API_BASE}/api/export/adult/excel${qs}`;
  },

  getPaediatricExportUrl(campId = null, onlyReviewed = false) {
    const params = new URLSearchParams();
    if (campId) params.append('camp_id', campId);
    if (onlyReviewed) params.append('only_reviewed', 'true');
    const token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
    if (token) params.append('token', token);
    const qs = params.toString() ? `?${params.toString()}` : '';
    return `${API_BASE}/api/export/paediatric/excel${qs}`;
  },

  getCampExportUrl(campId, format = 'xlsx', formType = null) {
    const params = new URLSearchParams();
    params.append('format', format);
    if (formType) params.append('type', formType);
    const token = (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token') || '').trim();
    if (token) params.append('token', token);
    return `${API_BASE}/api/camps/${encodeURIComponent(campId)}/export?${params.toString()}`;
  },

  async getForms() {
    return request('/api/forms');
  },

  async getFormStructure(formId) {
    return request(`/api/forms/${encodeURIComponent(formId)}`);
  },

  async getFormAttributes(formId) {
    return request(`/api/forms/${encodeURIComponent(formId)}/attributes`);
  },

  async getFormSchema(formId) {
    return request(`/api/forms/${encodeURIComponent(formId)}/schema`);
  },

  async getAIStatus() {
    return request('/api/ai/status');
  },

  async classifyTemplate(footerCode, headerText = null) {
    return request('/api/templates/classify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ footer_code: footerCode, header_text: headerText })
    });
  },

  async pairCase(historyPage, examPage, sessionId = null) {
    return request('/api/cases/pair', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        history_page: historyPage,
        exam_page: examPage,
        session_id: sessionId
      })
    });
  },

  async getTemplate(templateId, uiSchema = false) {
    const qs = uiSchema ? '?ui_schema=true' : '';
    return request(`/api/templates/${encodeURIComponent(templateId)}${qs}`);
  },

  async listTemplates() {
    return request('/api/templates');
  }
};

