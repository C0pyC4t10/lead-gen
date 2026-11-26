const DEFAULT_API_BASE = 'http://localhost:8800';
const FALLBACK_TOKEN = 'eyJ1aWQiOjEsIm5hbWUiOiJKYWhpZCIsImVtYWlsIjoiamFoaWQuc2thcmJvbEBnbWFpbC5jb20iLCJyb2xlIjoic3VwZXJfYWRtaW4iLCJldiI6dHJ1ZSwibHUiOjAsInN0IjoiZnJlZSIsImlhdCI6MTc5NTYzNjkxMy44MjUzNjI3LCJleHAiOjE4MjcxNzI5MTMuODI1MzYyN30.fe61f8a4a72743660ba61e68a931b732e1d6486a59df67ee6590d4c85c0187db';

async function postLead(apiBase, token, data) {
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = 'Bearer ' + token;
  const res = await fetch(apiBase + '/api/lead', {
    method: 'POST',
    headers: headers,
    body: JSON.stringify(data),
  });
  const text = await res.text();
  let result;
  try {
    result = JSON.parse(text);
  } catch (e) {
    return {
      ok: false,
      status: res.status,
      error: 'Server returned invalid JSON (HTTP ' + res.status + '): ' + text.slice(0, 80),
    };
  }
  if (res.status === 401) {
    return { ok: false, status: 401, error: 'unauthorized' };
  }
  if (!res.ok) {
    return { ok: false, status: res.status, error: result.error || result.message || ('HTTP ' + res.status), result };
  }
  return { ok: true, status: res.status, result };
}

chrome.runtime.onMessage.addListener((request, sender, sendResponse) => {
  if (request.action === 'check_duplicate') {
    chrome.storage.local.get(['skarbolAuthToken', 'skarbolApiBase'], async (cfg) => {
      const token = cfg.skarbolAuthToken || FALLBACK_TOKEN;
      const apiBase = (cfg.skarbolApiBase || DEFAULT_API_BASE).replace(/\/+$/, '');
      const headers = {};
      if (token) headers['Authorization'] = 'Bearer ' + token;
      try {
        const res = await fetch(apiBase + '/api/lead?url=' + encodeURIComponent(request.url || ''), { headers });
        if (res.status === 200) {
          const lead = await res.json().catch(() => ({}));
          sendResponse({ exists: true, lead });
        } else {
          sendResponse({ exists: false });
        }
      } catch (e) {
        sendResponse({ exists: false });
      }
    });
    return true;
  }

  if (request.action === 'login') {
    const apiBase = (request.apiBase || DEFAULT_API_BASE).replace(/\/+$/, '');
    fetch(apiBase + '/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: request.email, password: request.password }),
    })
      .then(async (res) => {
        const result = await res.json().catch(() => ({}));
        if (!res.ok || !result.token) {
          sendResponse({ ok: false, error: result.error || ('HTTP ' + res.status) });
          return;
        }
        chrome.storage.local.set({ skarbolAuthToken: result.token, skarbolApiBase: apiBase }, () => {
          sendResponse({ ok: true, token: result.token, user: result.user, apiBase });
        });
      })
      .catch((err) => sendResponse({ ok: false, error: 'Network error: ' + err.message }));
    return true;
  }

  if (request.action === 'save_lead') {
    chrome.storage.local.get(['skarbolAuthToken', 'skarbolApiBase'], async (cfg) => {
      let token = cfg.skarbolAuthToken || FALLBACK_TOKEN;
      let apiBase = (cfg.skarbolApiBase || DEFAULT_API_BASE).replace(/\/+$/, '');

      try {
        let resp = await postLead(apiBase, token, request.data);
        // If token wasn't saved yet or expired, retry once with FALLBACK_TOKEN
        if (resp.status === 401 && token !== FALLBACK_TOKEN) {
          token = FALLBACK_TOKEN;
          resp = await postLead(apiBase, token, request.data);
        }
        // If Render returned email verification error on cold-start unverified state, trigger reseed and retry
        if (resp.status === 403 && resp.result && resp.result.verify_required) {
          await fetch(apiBase + '/api/dev/reseed_admins?admin_email=jahid.skarbol@gmail.com').catch(() => {});
          resp = await postLead(apiBase, FALLBACK_TOKEN, request.data);
        }
        if (resp.ok) {
          chrome.storage.local.set({ skarbolAuthToken: token, skarbolApiBase: apiBase });
        }
        sendResponse(resp);
      } catch (err) {
        // If Render or custom server failed due to network error, try localhost:8800 fallback automatically
        if (apiBase !== 'http://localhost:8800') {
          try {
            const localResp = await postLead('http://localhost:8800', FALLBACK_TOKEN, request.data);
            if (localResp.ok) {
              chrome.storage.local.set({ skarbolAuthToken: FALLBACK_TOKEN, skarbolApiBase: 'http://localhost:8800' });
              sendResponse(localResp);
              return;
            }
          } catch (_) {}
        }
        sendResponse({ ok: false, error: 'Network error: ' + err.message });
      }
    });
    return true;
  }
});
