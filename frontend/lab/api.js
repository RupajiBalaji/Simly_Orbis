/**
 * Orbis Lab REST API Client (frontend/lab/api.js)
 * Interacts with the backend authoritative world-brain engine.
 */

const BASE_URL = '';

async function request(path, options = {}) {
  const url = `${BASE_URL}${path}`;
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  
  try {
    const res = await fetch(url, { ...options, headers });
    if (!res.ok) {
      let errorMsg = `Server error (${res.status})`;
      try {
        const errJson = await res.json();
        errorMsg = errJson.detail || errorMsg;
      } catch (_) {}
      throw new Error(errorMsg);
    }
    return await res.json();
  } catch (err) {
    console.error(`API request failed on ${path}:`, err);
    throw err;
  }
}

export const api = {
  async getExperiments() {
    return await request('/api/lab/experiments');
  },

  async getExperiment(experimentId) {
    return await request(`/api/lab/experiments/${encodeURIComponent(experimentId)}`);
  },

  async createSession(experimentId, nickname = 'Researcher', options = {}) {
    const payload = { experiment_id: experimentId, nickname };
    const headers = {};
    if (options && options.assignmentId) {
      const studentToken = sessionStorage.getItem('orbis_student_token') || '';
      if (studentToken) {
        headers['Authorization'] = `Bearer ${studentToken}`;
      }
      payload.assignment_id = options.assignmentId;
    }
    return await request('/api/lab/sessions', {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
    });
  },

  async submitAssignment(assignmentId, sessionId) {
    const studentToken = sessionStorage.getItem('orbis_student_token') || '';
    const res = await fetch(`/api/classroom/student/assignments/${encodeURIComponent(assignmentId)}/submit`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(studentToken ? { Authorization: `Bearer ${studentToken}` } : {}),
      },
      body: JSON.stringify({ session_id: sessionId }),
    });
    if (!res.ok) {
      let detail = '';
      try {
        const errJson = await res.json();
        detail = errJson.detail || '';
      } catch (_) {}
      if (res.status === 401) {
        throw new Error('Your student session has expired. Please rejoin your class from Student Class View.');
      }
      if (res.status === 403) {
        throw new Error(detail || 'You are not allowed to submit this session to that assignment.');
      }
      if (res.status === 409) {
        throw new Error('This session has already been submitted.');
      }
      if (res.status === 422) {
        throw new Error(detail || 'Finish all steps first before submitting.');
      }
      throw new Error(detail || `Submission failed (${res.status}).`);
    }
    return await res.json();
  },

  async getSession(sessionId) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}`);
  },

  async getAvailableActions(sessionId) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}/available-actions`);
  },

  async applyAction(sessionId, action, target = null, params = {}) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}/actions`, {
      method: 'POST',
      body: JSON.stringify({ action, target, params }),
    });
  },

  async submitAction(sessionId, action, target = null, params = {}) {
    return await this.applyAction(sessionId, action, target, params);
  },

  async finishSession(sessionId, payload = null) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}/finish`, {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
    });
  },

  async runTrial(params) {
    return await request('/api/trial/run', {
      method: 'POST',
      body: JSON.stringify(params),
    });
  },

  async runTrialV2(regimen, cohort = {}) {
    return await request('/api/trial/v2/run', {
      method: 'POST',
      body: JSON.stringify({ regimen, cohort }),
    });
  },

  async compareTrial(regimenA, regimenB = null) {
    return await request('/api/trial/compare', {
      method: 'POST',
      body: JSON.stringify({ regimen_a: regimenA, regimen_b: regimenB }),
    });
  },

  async compareTrialV2(regimenA, regimenB, cohort = {}) {
    return await request('/api/trial/v2/compare', {
      method: 'POST',
      body: JSON.stringify({ regimen_a: regimenA, regimen_b: regimenB, cohort }),
    });
  },

  async exportTrialV2Csv(regimen, cohort = {}) {
    const res = await fetch('/api/trial/v2/export_csv', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ regimen, cohort }),
    });
    return await res.text();
  },

  async getLeaderboard(experimentId) {
    return await request(`/api/lab/leaderboard?experiment_id=${encodeURIComponent(experimentId)}`);
  },

  async queryMentor(sessionId, mode, question = null) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}/mentor`, {
      method: 'POST',
      body: JSON.stringify({ mode, question }),
    });
  },

  async planAgent(sessionId, text) {
    return await request(`/api/lab/sessions/${encodeURIComponent(sessionId)}/agent/plan`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    });
  },

  async getRealityChecks(moduleId, full = false) {
    return await request(`/api/modules/${encodeURIComponent(moduleId)}/reality-check${full ? '?full=true' : ''}`);
  },

  async getAllRealityChecks() {
    return await request('/api/modules/reality-checks/all');
  },

  async getModelCard(moduleId) {
    return await request(`/api/modules/${encodeURIComponent(moduleId)}/model-card`);
  },

  async getHealth() {
    return await request('/api/health');
  },

  async getPing() {
    return await request('/api/ping');
  },

  async getValidationSummary(refresh = false) {
    return await request(`/api/validation/summary${refresh ? '?refresh=true' : ''}`);
  },
};


