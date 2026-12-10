/* Daily Checkin browser login helper.
 * Connects the local workbench's helper page to this browser's login state.
 * No cookie access, no browsing history; only the OAuth callback URL or the
 * site's own localStorage session keys for jobs this helper started. */

const api = (typeof chrome !== 'undefined' ? chrome : browser);
const HELPER_PATH = '/browser-login.html';
const TICKET_SHAPE = /^[A-Za-z0-9_-]{40,100}$/;
const CLIENT_SHAPE = /^[A-Za-z0-9_-]{32,100}$/;

const nonce = () => {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '')).join('');
};

function sourceURL(raw) {
  try {
    const url = new URL(raw);
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.pathname !== HELPER_PATH
        || url.username || url.password || url.search) return null;
    const ticket = url.hash.slice(1);
    return TICKET_SHAPE.test(ticket) ? {base: url.origin, ticket} : null;
  } catch { return null; }
}

async function request(job, action, body) {
  const response = await fetch(job.base + '/api/browser-relay/' + action, {
    method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? {'X-Browser-Relay-Ticket': job.ticket}
      : {'X-Browser-Relay-Ticket': job.ticket, 'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: 'omit', cache: 'no-store', redirect: 'error',
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error('relay ' + action + ' failed: ' + response.status);
  return response.json();
}

const state = {job: null};

async function begin(sender) {
  if (state.job) return;
  const source = sourceURL(sender.url);
  if (!source || sender.frameId !== 0) return;
  const client = nonce();
  const job = {base: source.base, ticket: source.ticket, client, tabId: sender.tab.id, delivered: false};
  state.job = job;
  try {
    const claim = await request(job, 'claim', {client, helper_version: '1.0.0'});
    if (claim.mode === 'site') {
      await runSiteLogin(job, claim);
    } else {
      await runOAuth(job, claim);
    }
  } catch (error) {
    console.info('[daily-checkin] relay claim failed:', error && error.message);
    state.job = null;
  }
}

async function runOAuth(job, claim) {
  // Intercept the site's OAuth callback (main frame only) and route it to this
  // extension's callback page, keeping the provider's query intact.
  const authorization = new URL(claim.authorization_url);
  const stateParameter = authorization.searchParams.get('state') || '';
  const callbackOrigin = new URL(claim.callback_origin || authorization.origin);
  const callbackPath = claim.callback_path || '/oauth/' + (authorization.hostname.includes('github') ? 'github' : 'linuxdo');
  const callbackTarget = callbackOrigin.origin + callbackPath;
  const extensionCallback = api.runtime.getURL('callback.html');
  const rule = {
    id: 1,
    priority: 1,
    condition: {
      urlFilter: urlFilterFor(callbackTarget, stateParameter),
      resourceTypes: ['main_frame'],
    },
    action: {
      type: 'redirect',
      redirect: {regexSubstitution: extensionCallback + '#\\0'},
    },
  };
  try {
    await api.declarativeNetRequest.updateDynamicRules({removeRuleIds: [1], addRules: [rule]});
  } catch (error) {
    console.info('[daily-checkin] DNR rule failed:', error && error.message);
  }
  await api.tabs.create({url: claim.authorization_url, openerTabId: job.tabId});
  // The callback content script posts back; poll the relay state until done.
  startProgressPolling(job);
}

function urlFilterFor(target, stateParameter) {
  // Escape regex metacharacters in the target URL, then require the exact state.
  const escaped = target.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return '^' + escaped + '\\?.*state=' + encodeURIComponent(stateParameter).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

async function runSiteLogin(job, claim) {
  const tab = await api.tabs.create({url: claim.authorization_url, openerTabId: job.tabId});
  job.siteTabId = tab.id;
  await api.alarms.create('daily-checkin-site-poll', {periodInMinutes: 0.5});
  startProgressPolling(job);
}

async function pollSiteCredentials(job) {
  if (!job.siteTabId) return;
  try {
    const [result] = await api.scripting.executeScript({
      target: {tabId: job.siteTabId},
      func: () => {
        try {
          const read = key => localStorage.getItem(key);
          let uid = null;
          for (const key of ['user', 'auth_user']) {
            try {
              const user = JSON.parse(read(key) || 'null');
              const value = user?.id ?? user?.user?.id;
              if (value != null && /^[0-9]+$/.test(String(value))) { uid = String(value); break; }
            } catch {}
          }
          const token = read('auth_token');
          return {uid, token};
        } catch { return {uid: null, token: null}; }
      },
    });
    if (result?.result?.uid && result?.result?.token) {
      await request(job, 'credentials', {
        client: job.client,
        credentials: {uid: result.result.uid, token: result.result.token},
      });
    }
  } catch (error) {
    console.info('[daily-checkin] site poll failed:', error && error.message);
  }
}

function startProgressPolling(job) {
  const timer = setInterval(async () => {
    try {
      const value = await request(job, 'state');
      if (value.status === 'done' || value.status === 'error' || value.status === 'cancelled') {
        clearInterval(timer);
        cleanup(job);
      }
    } catch {
      clearInterval(timer);
      cleanup(job);
    }
  }, 1500);
}

async function cleanup(job) {
  if (state.job === job) state.job = null;
  try { await api.declarativeNetRequest.updateDynamicRules({removeRuleIds: [1]}); } catch {}
  try { await api.alarms.clear('daily-checkin-site-poll'); } catch {}
  try { await api.tabs.remove(job.tabId); } catch {}
}

api.runtime.onMessage.addListener((message, sender) => {
  if (message?.type === 'connect') begin(sender);
  else if (message?.type === 'callback') deliverCallback(message.url);
  return false;
});

async function deliverCallback(url) {
  const job = state.job;
  if (!job || job.delivered) return;
  job.delivered = true;  // Persist-before-send: an uncertain POST must not replay.
  try {
    await request(job, 'callback', {client: job.client, callback: url});
  } catch (error) {
    console.info('[daily-checkin] callback delivery failed:', error && error.message);
  }
}

api.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === 'daily-checkin-site-poll' && state.job) pollSiteCredentials(state.job);
});

api.runtime.onInstalled.addListener(() => {
  api.alarms.create('daily-checkin-relay-cleanup', {periodInMinutes: 1});
});
api.runtime.onStartup.addListener(() => {
  api.alarms.create('daily-checkin-relay-cleanup', {periodInMinutes: 1});
});
