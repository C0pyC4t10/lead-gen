const fieldsConfig = [
  { key: 'business_name', label: 'Business Name' },
  { key: 'category', label: 'Category' },
  { key: 'followers', label: 'Followers' },
  { key: 'email', label: 'Email' },
  { key: 'phone', label: 'Phone' },
  { key: 'website', label: 'Website' },
  { key: 'has_website', label: 'Has Website' },
  { key: 'address', label: 'Address' },
  { key: 'last_post_date', label: 'Last Post Date' },
  { key: 'url', label: 'Page URL' },
];

function hasSupportedUrl(url) {
  return /^https?:\/\/(www\.)?(facebook\.com|instagram\.com)\//.test(url);
}

function getPlatform(url) {
  if (/facebook\.com/.test(url)) return 'facebook';
  if (/instagram\.com/.test(url)) return 'instagram';
  return 'unknown';
}

function getPostDateStatus(text) {
  if (!text) return '⚪ Unknown';
  const parsed = new Date(text);
  if (!isNaN(parsed.getTime())) {
    const diffDays = Math.floor((Date.now() - parsed.getTime()) / 86400000);
    if (diffDays <= 50) return '🟢 Active';
    if (diffDays <= 90) return '🟡 Slow';
    return '🔴 Inactive';
  }
  const t = text.toLowerCase();
  if (/just now/i.test(t) || /min/i.test(t)) return '🟢 Active';
  const num = parseInt(t.match(/\d+/)?.[0] || '0', 10);
  if (/hour/i.test(t)) return '🟢 Active';
  if (/day/i.test(t)) {
    if (num <= 50) return '🟢 Active';
    if (num <= 90) return '🟡 Slow';
    return '🔴 Inactive';
  }
  if (/week/i.test(t)) {
    if (num <= 7) return '🟢 Active';
    if (num <= 13) return '🟡 Slow';
    return '🔴 Inactive';
  }
  if (/month/i.test(t)) return '🔴 Inactive';
  if (/year/i.test(t)) return '🔴 Inactive';
  return '⚪ Unknown';
}

function isEmpty(value) {
  return value === undefined || value === null || value === '';
}

function getFieldId(key) {
  return 'field_' + key;
}

function renderFields(data) {
  const container = document.getElementById('fields');
  container.innerHTML = '';
  for (const cfg of fieldsConfig) {
    const val = data[cfg.key];
    const div = document.createElement('div');
    div.className = 'field';
    const id = getFieldId(cfg.key);
    const displayVal = isEmpty(val) ? '' : val;
    const placeholder = 'Not found';
    let inputHtml;
    if (cfg.key === 'has_website') {
      inputHtml = `<select class="field-input" id="${id}">
        <option value="" ${displayVal === '' ? 'selected' : ''}>Not found</option>
        <option value="Yes" ${displayVal === 'Yes' || displayVal === true || displayVal === 'true' ? 'selected' : ''}>Yes</option>
        <option value="No" ${displayVal === 'No' || displayVal === false || displayVal === 'false' || displayVal === '' ? 'selected' : ''}>No</option>
        <option value="Broken" ${displayVal === 'Broken' || displayVal === 'broken' ? 'selected' : ''}>Broken</option>
      </select>`;
    } else {
      inputHtml = `<input type="text" class="field-input" id="${id}" value="${escapeHtml(displayVal)}" placeholder="${placeholder}" />`;
    }
    div.innerHTML = `
      <div class="field-label">${cfg.label}</div>
      ${inputHtml}
    `;
    container.appendChild(div);
  }
}

function escapeHtml(str) {
  const d = document.createElement('div');
  d.textContent = str;
  return d.innerHTML;
}

function renderScore(score) {
  const badge = document.getElementById('scoreBadge');
  const detail = document.getElementById('scoreDetail');
  badge.textContent = score;
  badge.className = 'score-badge';
  if (score <= 4) {
    badge.classList.add('red');
    detail.textContent = 'Low priority — verify before outreach';
  } else if (score <= 6) {
    badge.classList.add('yellow');
    detail.textContent = 'Promising — add to outreach queue';
  } else {
    badge.classList.add('green');
    detail.textContent = 'Strong lead — prioritize outreach';
  }
}

function showStatus(message, type) {
  const el = document.getElementById('status');
  el.textContent = message;
  el.className = 'status ' + type;
  el.style.display = 'block';
  setTimeout(() => { el.style.display = 'none'; }, 4000);
}

async function getCurrentTabUrl() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs[0] ? tabs[0].url : null;
}

document.addEventListener('DOMContentLoaded', async () => {
  const loading = document.getElementById('loading');
  const noPage = document.getElementById('noPage');
  const dataSection = document.getElementById('dataSection');
  const btnSave = document.getElementById('btnSave');
  const btnCopyEmail = document.getElementById('btnCopyEmail');
  const btnCopyPhone = document.getElementById('btnCopyPhone');
  const authBanner = document.getElementById('authBanner');
  const tokenInput = document.getElementById('tokenInput');
  const btnSaveToken = document.getElementById('btnSaveToken');

  const DEFAULT_API_BASE = 'http://localhost:8800';
  const FALLBACK_TOKEN = 'eyJ1aWQiOjEsIm5hbWUiOiJKYWhpZCIsImVtYWlsIjoiamFoaWQuc2thcmJvbEBnbWFpbC5jb20iLCJyb2xlIjoic3VwZXJfYWRtaW4iLCJldiI6dHJ1ZSwibHUiOjAsInN0IjoiZnJlZSIsImlhdCI6MTc5NTYzNjkxMy44MjUzNjI3LCJleHAiOjE4MjcxNzI5MTMuODI1MzYyN30.fe61f8a4a72743660ba61e68a931b732e1d6486a59df67ee6590d4c85c0187db';

  function updateServerLabels(apiBase) {
    const apiBaseLabel = document.getElementById('apiBaseLabel');
    if (apiBaseLabel) apiBaseLabel.textContent = apiBase;
    const connServerLabel = document.getElementById('connServerLabel');
    if (connServerLabel) connServerLabel.textContent = apiBase;
    const apiBaseInput = document.getElementById('apiBaseInput');
    if (apiBaseInput) apiBaseInput.value = apiBase;
  }

  chrome.storage.local.get(['skarbolAuthToken', 'skarbolNotifyTelegram', 'skarbolApiBase'], (cfg) => {
    const token = cfg.skarbolAuthToken || FALLBACK_TOKEN;
    const apiBase = cfg.skarbolApiBase || DEFAULT_API_BASE;
    if (!cfg.skarbolAuthToken) {
      chrome.storage.local.set({ skarbolAuthToken: token, skarbolApiBase: apiBase });
    }
    if (authBanner) authBanner.style.display = 'none';
    if (cfg.skarbolNotifyTelegram === false) {
      const chk = document.getElementById('chkNotifyTelegram');
      if (chk) chk.checked = false;
    }
    updateServerLabels(apiBase);
  });

  const btnToggleConn = document.getElementById('btnToggleConn');
  if (btnToggleConn && authBanner) {
    btnToggleConn.addEventListener('click', (e) => {
      e.preventDefault();
      authBanner.style.display = authBanner.style.display === 'none' ? 'block' : 'none';
    });
  }

  function setServerUrl(v) {
    const clean = (v || '').trim().replace(/\/+$/, '');
    if (!clean) return;
    chrome.storage.local.set({ skarbolApiBase: clean }, () => {
      updateServerLabels(clean);
      showStatus('Server URL saved: ' + clean, 'success');
    });
  }

  const useLocalServer = document.getElementById('useLocalServer');
  if (useLocalServer) {
    useLocalServer.addEventListener('click', (e) => {
      e.preventDefault();
      setServerUrl('http://localhost:8800');
    });
  }
  const useRenderServer = document.getElementById('useRenderServer');
  if (useRenderServer) {
    useRenderServer.addEventListener('click', (e) => {
      e.preventDefault();
      setServerUrl('https://lead-gen-phcw.onrender.com');
    });
  }

  const changeLink = document.getElementById('changeServer');
  const serverRow = document.getElementById('serverRow');
  if (changeLink && serverRow) {
    changeLink.addEventListener('click', (e) => {
      e.preventDefault();
      serverRow.style.display = serverRow.style.display === 'none' ? 'block' : 'none';
    });
  }
  const btnSaveServer = document.getElementById('btnSaveServer');
  if (btnSaveServer) {
    btnSaveServer.addEventListener('click', () => {
      setServerUrl(document.getElementById('apiBaseInput').value);
    });
  }

  const btnQuickLogin = document.getElementById('btnQuickLogin');
  if (btnQuickLogin) {
    btnQuickLogin.addEventListener('click', () => {
      const email = (document.getElementById('loginEmail').value || '').trim();
      const password = document.getElementById('loginPassword').value || '';
      const apiBase = (document.getElementById('apiBaseInput').value || DEFAULT_API_BASE).trim().replace(/\/+$/, '');
      if (!email || !password) {
        showStatus('Enter your email and password to connect.', 'error');
        return;
      }
      btnQuickLogin.disabled = true;
      btnQuickLogin.textContent = '...';
      chrome.runtime.sendMessage({ action: 'login', email, password, apiBase }, (resp) => {
        btnQuickLogin.disabled = false;
        btnQuickLogin.textContent = 'Connect';
        if (resp && resp.ok) {
          if (authBanner) authBanner.style.display = 'none';
          updateServerLabels(resp.apiBase || apiBase);
          showStatus('Connected as ' + (resp.user && resp.user.name ? resp.user.name : email), 'success');
        } else {
          showStatus(resp && resp.error ? 'Login failed: ' + resp.error : 'Could not connect to server', 'error');
        }
      });
    });
  }

  if (btnSaveToken) {
    btnSaveToken.addEventListener('click', () => {
      const t = (tokenInput.value || '').trim();
      if (!t) { tokenInput.focus(); return; }
      chrome.storage.local.set({ skarbolAuthToken: t }, () => {
        if (authBanner) authBanner.style.display = 'none';
        showStatus('Token saved. You can now save leads.', 'success');
      });
    });
    tokenInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') btnSaveToken.click();
    });
  }

  const chkNt = document.getElementById('chkNotifyTelegram');
  if (chkNt) {
    chkNt.addEventListener('change', () => {
      chrome.storage.local.set({ skarbolNotifyTelegram: chkNt.checked });
    });
  }

  const tabUrl = await getCurrentTabUrl();

  if (!tabUrl || !hasSupportedUrl(tabUrl)) {
    loading.style.display = 'none';
    noPage.style.display = 'block';
    return;
  }

  const platform = getPlatform(tabUrl);

  // Normalize tab URL
  function normalizeTabUrl(url) {
    try {
      const u = new URL(url);
      u.searchParams.delete('sk');
      u.searchParams.delete('v');
      u.searchParams.delete('ref');
      u.searchParams.delete('__tn__');
      u.searchParams.delete('igsh');
      u.searchParams.delete('igshid');
      u.hash = '';
      return u.toString().replace(/\/+$/, '');
    } catch (_) { return url; }
  }

  const tabId = await (async () => {
    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    return tabs[0] ? tabs[0].id : null;
  })();

  function sanitizeLeadData(data, fallbackUrl) {
    if (!data) return data;
    if (data.business_name) {
      data.business_name = data.business_name
        .replace(/^\(\d+\+?\)\s*/, '')
        .replace(/\s*[|—–-]\s*Facebook.*$/i, '')
        .split('\n')[0]
        .trim();
    }
    if (
      !data.business_name ||
      /^(facebook|all|posts|about|reels|photos|videos|followers|following|more|mentions|reviews|featured|details|links|services|offers|communities)$/i.test(data.business_name) ||
      /^[\d,.]+\s*[kmb]?\+?(\s*(followers|likes|following|reviews).*)?$/i.test(data.business_name) ||
      /^may be an? /i.test(data.business_name) ||
      /^image may contain/i.test(data.business_name)
    ) {
      try {
        const p = new URL(data.url || fallbackUrl).pathname.replace(/\/$/, '').split('/').filter(Boolean);
        if (p.length && p[0] !== 'profile.php' && p[0] !== 'pages') {
          data.business_name = decodeURIComponent(p[0]).replace(/[-_]/g, ' ');
        }
      } catch (_) {}
    }
    return data;
  }

  // Ask content script for a live extraction first (takes ~20ms), then fall back to chrome.storage.local
  const liveResult = await new Promise((resolve) => {
    if (!tabId) return resolve(null);
    chrome.tabs.sendMessage(tabId, { action: 'extract_now' }, (resp) => {
      if (chrome.runtime.lastError || !resp || !resp.ok || !resp.data) {
        resolve(null);
      } else {
        resolve(resp.data);
      }
    });
  });

  chrome.storage.local.get('currentLead', (result) => {
    loading.style.display = 'none';

    const tabNormalized = normalizeTabUrl(tabUrl);
    const mainUrl = tabNormalized.replace(/\/about\/?$/i, '');
    const storedLead = result.currentLead;
    const storedUrl = storedLead ? normalizeTabUrl(storedLead.url || '') : '';
    const storedMatchesTab = storedLead && (storedUrl === tabNormalized || storedUrl === mainUrl);

    let data = null;
    if (liveResult && liveResult.business_name) {
      data = { ...(storedMatchesTab ? storedLead : {}), ...liveResult };
      if (!data.last_post_date && storedMatchesTab && storedLead.last_post_date) {
        data.last_post_date = storedLead.last_post_date;
      }
    } else if (storedMatchesTab) {
      data = storedLead;
    }

    if (!data) {
      noPage.style.display = 'block';
      const pageName = platform === 'instagram' ? 'Instagram' : 'Facebook';
      noPage.querySelector('p').textContent = 'No data extracted yet. Refresh the ' + pageName + ' page and try again.';
      return;
    }

    dataSection.style.display = 'block';
    data = sanitizeLeadData(data, tabUrl);
    renderFields(data);
    renderScore(data.qualification_score);

    function readField(key) {
      const el = document.getElementById(getFieldId(key));
      if (!el) return '';
      if (el.tagName === 'SELECT') return el.value === 'Not found' ? '' : el.value;
      return el.value.trim();
    }

    btnCopyEmail.addEventListener('click', () => {
      navigator.clipboard.writeText(readField('email') || data.email).then(() => {
        showStatus('Email copied to clipboard', 'success');
      });
    });

    btnCopyPhone.addEventListener('click', () => {
      navigator.clipboard.writeText(readField('phone') || data.phone).then(() => {
        showStatus('Phone copied to clipboard', 'success');
      });
    });

    btnSave.addEventListener('click', () => {
      btnSave.disabled = true;
      btnSave.textContent = 'Saving…';

      const finalBusinessName = readField('business_name') || data.business_name || '';
      const finalCategory = readField('category') || data.category || '';
      const finalFollowers = readField('followers') || data.followers || '';
      const finalEmail = readField('email') || data.email || '';
      const finalPhone = readField('phone') || data.phone || '';
      const finalWebsite = readField('website') || data.website || '';
      const finalHasWebsite = readField('has_website') === 'Yes';
      const finalAddress = readField('address') || data.address || '';
      const finalLastPostDate = readField('last_post_date') || data.last_post_date || '';
      const finalUrl = readField('url') || data.url || '';

      const followUpDate = (data.qualification_score || 0) >= 8
        ? new Date(Date.now() + 3 * 86400000).toISOString().split('T')[0]
        : '';

      let notes = 'Auto-extracted via extension.';

      const notifyTelegram = document.getElementById('chkNotifyTelegram').checked;

      const lead = {
        date: new Date().toISOString().split('T')[0],
        platform: platform,
        business_name: finalBusinessName,
        page_url: finalUrl,
        followers: finalFollowers,
        email: finalEmail,
        phone: finalPhone,
        website: finalWebsite,
        has_website: finalHasWebsite ? 'true' : 'false',
        address: finalAddress,
        last_post_date: finalLastPostDate,
        category: finalCategory,
        qualification_score: data.qualification_score || 5,
        status: 'new',
        notes: notes,
        follow_up_date: followUpDate,
        notify_telegram: notifyTelegram,
      };

      chrome.runtime.sendMessage({ action: 'save_lead', data: lead }, (response) => {
        btnSave.disabled = false;
        btnSave.textContent = 'Save Lead';
        if (chrome.runtime.lastError) {
          showStatus('Error: ' + chrome.runtime.lastError.message, 'error');
          return;
        }
        if (response && response.ok) {
          const telegramStatus = notifyTelegram ? ' + Telegram notified' : ' (DB only)';
          showStatus('Lead saved successfully' + telegramStatus, 'success');
        } else if (response && response.error === 'unauthorized') {
          document.getElementById('authBanner').style.display = 'block';
          showStatus('Not connected. Paste your API token above to enable saving.', 'error');
        } else {
          showStatus(response && response.error ? 'Error: ' + response.error : 'Could not connect to server', 'error');
        }
      });
    });
  });
});
