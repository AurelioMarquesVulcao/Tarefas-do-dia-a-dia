const API_ROOT = (() => {
  let base = window.location.href;
  if (!base.endsWith('/')) base += '/';
  return new URL('api/v1/', base);
})();
let csrfToken = '';
let remoteToday = null;
let remoteTimer = null;
let analyticsRequestId = 0;
let serverEpoch = Date.now();
let monotonicBase = performance.now();
const pendingCommandPrefix = 'rotina-pending-command:';
window.rotinaNow = () => serverEpoch + performance.now() - monotonicBase;

function commandFingerprint(method, path, body) {
  const value = `${method}\n${path}\n${body || ''}`;
  let first = 0x811c9dc5, second = 0x9e3779b9;
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    first = Math.imul(first ^ code, 0x01000193);
    second = Math.imul(second ^ code, 0x5bd1e995);
  }
  return `${(first >>> 0).toString(16).padStart(8, '0')}${(second >>> 0).toString(16).padStart(8, '0')}`;
}

function newIdempotencyKey() {
  if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('');
}

async function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const {idempotency, ...fetchOptions} = options;
  const headers = new Headers(options.headers || {});
  if (options.body) headers.set('Content-Type', 'application/json');
  if (csrfToken && !['GET', 'HEAD'].includes(method)) {
    headers.set('X-CSRF-Token', csrfToken);
  }
  let fingerprint = null;
  if (idempotency) {
    if (typeof idempotency === 'string') headers.set('Idempotency-Key', idempotency);
    else {
      fingerprint = commandFingerprint(method, path, options.body);
      const storeKey = pendingCommandPrefix + fingerprint;
      let key = null;
      try { key = sessionStorage.getItem(storeKey); } catch (_) {}
      if (!key) {
        key = newIdempotencyKey();
        try { sessionStorage.setItem(storeKey, key); } catch (_) {}
      }
      headers.set('Idempotency-Key', key);
    }
  }
  let response;
  try {
    response = await fetch(new URL(path.replace(/^\//, ''), API_ROOT), {
      ...fetchOptions, method, headers, credentials: 'same-origin', cache: 'no-store'
    });
  } catch (_) {
    throw new Error('Sem resposta do servidor. O pedido ficou guardado para tentar novamente.');
  }
  const data = response.status === 204 ? {} : await response.json().catch(() => ({}));
  if (fingerprint) {
    try { sessionStorage.removeItem(pendingCommandPrefix + fingerprint); } catch (_) {}
  }
  if (!response.ok) throw new Error(data?.detail?.message || data?.error?.message || `Erro ${response.status}`);
  return data;
}

function notice(message) {
  let node = document.getElementById('rotina-notice');
  if (!node) {
    node = document.createElement('div');
    node.id = 'rotina-notice';
    node.setAttribute('role', 'status');
    node.style.cssText = 'position:fixed;z-index:10001;left:16px;right:16px;bottom:24px;margin:auto;max-width:560px;padding:14px 18px;border-radius:14px;background:#25332d;color:white;box-shadow:0 8px 28px #0004;font:600 15px system-ui';
    document.body.append(node);
  }
  node.textContent = message;
  node.hidden = false;
  clearTimeout(node._timer);
  node._timer = setTimeout(() => { node.hidden = true; }, 4500);
}

function showLogin() {
  if (document.getElementById('rotina-login')) return;
  const cover = document.createElement('div');
  cover.id = 'rotina-login';
  cover.style.cssText = 'position:fixed;inset:0;z-index:10000;display:grid;place-items:center;padding:20px;background:#f9f4e9f2;font-family:system-ui';
  const card = document.createElement('form');
  card.style.cssText = 'width:min(100%,400px);box-sizing:border-box;padding:28px;border-radius:22px;background:white;box-shadow:0 12px 45px #3332;display:grid;gap:14px';
  const title = document.createElement('h1'); title.textContent = 'Rotina da Casa';
  const intro = document.createElement('p'); intro.textContent = 'Acesso automático como Aurelio, disponível somente pela rede Tailscale da casa.';
  const button = document.createElement('button'); button.type = 'submit'; button.textContent = 'Conectando à casa…';
  const localButton = document.createElement('button'); localButton.type = 'button'; localButton.textContent = 'Usar só neste dispositivo'; localButton.style.cssText = 'padding:12px;border:1px solid #687a57;border-radius:10px;background:white;color:#40513b;font:600 14px system-ui';
  localButton.addEventListener('click', () => { cover.remove(); notice('Modo local: os dados ficam neste dispositivo e ainda não sincronizam.'); });
  const status = document.createElement('p'); status.setAttribute('role', 'alert'); status.style.color = '#a32';
  button.style.cssText = 'padding:14px;border:0;border-radius:10px;background:#687a57;color:white;font:700 16px system-ui';
  card.append(title, intro, button, localButton, status); cover.append(card); document.body.append(cover);
  async function connect() {
    button.disabled = true; button.textContent = 'Conectando à casa…'; status.textContent = '';
    try {
      const result = await api('auth/auto-login', {method: 'POST'});
      csrfToken = result.csrfToken;
      await refreshRemote();
      cover.remove();
      notice('Conectado à rotina da casa.');
    } catch (error) {
      status.textContent = `${error.message}. Confira se o Tailscale está conectado e tente novamente.`;
      button.textContent = 'Tentar novamente'; button.disabled = false;
    }
  }
  card.addEventListener('submit', event => { event.preventDefault(); connect(); });
  connect();
}

async function refreshRemote() {
  const [today, timer] = await Promise.all([api('today'), api('timer')]);
  remoteToday = today; remoteTimer = timer;
  serverEpoch = Date.parse(today.serverNow); monotonicBase = performance.now();
  window.rotinaApp.applyRemote(today, timer);
  const remoteExecutions = [...(timer.history || []), ...(timer.suspended || []), ...(today.foreground ? [today.foreground] : [])];
  for (const session of window.rotinaApp.state.sessions) {
    const source = remoteExecutions.find(item => (item.id || item._id) === session.id);
    if (source) session.revision = source.revision || 0;
  }
  if (timer.gap) {
    const summary = timer.gap.summary || timer.gapSummary || {};
    window.rotinaApp.state.gap = {
      elapsed: summary.elapsedMs ?? timer.gap.durationMs ?? 0,
      running: timer.gap.kind === 'gap',
      started: Date.parse(summary.serverNow || today.serverNow)
    };
    window.rotinaApp.render();
  }
  if (window.rotinaApp.getAnalyticsSelection?.().screen === 'rotina') await refreshRemoteAnalytics();
}

async function refreshRemoteAnalytics() {
  if (!csrfToken) return;
  const selection = window.rotinaApp.getAnalyticsSelection?.();
  if (!selection || selection.screen !== 'rotina') return;
  const requestId = ++analyticsRequestId;
  const parameter = selection.mode === 'dia' ? `day=${encodeURIComponent(selection.day)}` : `month=${encodeURIComponent(selection.month)}`;
  window.rotinaApp.setRemoteAnalytics(null, 'loading');
  try {
    const result = await api(`analytics?${parameter}`);
    if (requestId === analyticsRequestId) window.rotinaApp.setRemoteAnalytics(result, 'ready');
  } catch (error) {
    if (requestId === analyticsRequestId) window.rotinaApp.setRemoteAnalytics(null, 'error', error.message);
  }
}

async function startRemote(task, customTitle = null) {
  const result = await api('executions', {
    method: 'POST', idempotency: true,
    body: JSON.stringify({taskId: task?.apiId || null, customTitle, expectedRevision: window.rotinaApp.state.revision || 0})
  });
  window.rotinaApp.setExecution(result, task);
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
}

async function interruptRemote(execution, task, customTitle = null) {
  const body = {
    taskId: task?.apiId || null,
    customTitle,
    reason: task?.title || customTitle,
    expectedRevision: window.rotinaApp.state.revision || 0
  };
  const result = await api(`executions/${encodeURIComponent(execution.id)}/interrupt`, {
    method: 'POST', idempotency: true, body: JSON.stringify(body)
  });
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
  return result;
}

async function actionRemote(action, execution, extra = {}) {
  const result = await api(`executions/${encodeURIComponent(execution.id)}/${action}`, {
    method: 'POST', idempotency: true,
    body: JSON.stringify({expectedRevision: window.rotinaApp.state.revision || 0, ...extra})
  });
  window.rotinaApp.applyAction(result, action);
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
}

async function gapActionRemote(action) {
  const gapId = remoteTimer?.state?.gapId;
  if (!gapId) throw new Error('Não encontrei um intervalo aberto. Vou atualizar o estado.');
  const result = await api(`gaps/${encodeURIComponent(gapId)}/${action}`, {
    method: 'POST', idempotency: true,
    body: JSON.stringify({expectedRevision: window.rotinaApp.state.revision || 0})
  });
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
  return result;
}

async function updateExecutionRemote(execution, stairs, effort) {
  const result = await api(`executions/${encodeURIComponent(execution.id)}`, {
    method: 'PATCH', idempotency: true,
    body: JSON.stringify({stairs, effort, expectedRevision: execution.revision || 0})
  });
  execution.revision = result.revision;
  execution.stairs = stairs;
  execution.effort = effort;
}

function handleRemoteClick(event) {
  const button = event.target.closest('button');
  if (!button || !csrfToken) return;
  const action = button.dataset.action;
  if (action === 'retry-analytics') {
    event.preventDefault(); event.stopImmediatePropagation();
    refreshRemoteAnalytics(); return;
  }
  if (button.dataset.analysis || button.dataset.go === 'rotina') {
    setTimeout(refreshRemoteAnalytics, 0);
    return;
  }
  const task = button.dataset.start ? window.rotinaApp.tasks.find(item => item.id === button.dataset.start) : null;
  let work = null;
  if (task) {
    const current = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    work = current ? interruptRemote(current, task) : startRemote(task);
  }
  else if (action === 'start-custom') {
    const name = document.getElementById('custom-name')?.value.trim();
    if (!name) return;
    if (name.length > 80) { notice('O nome da atividade pode ter até 80 caracteres.'); return; }
    const current = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    work = current ? interruptRemote(current, null, name) : startRemote(null, name);
  } else if (action === 'pause' && window.rotinaApp.state.activeId) {
    const active = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    if (active) work = actionRemote(active.status === 'running' ? 'pause' : 'resume', active);
  } else if (action === 'finish' && window.rotinaApp.state.activeId) {
    const active = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    if (active) work = actionRemote('complete', active);
  } else if (action === 'cancel' && window.rotinaApp.state.activeId) {
    const active = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    if (active) {
      event.preventDefault(); event.stopImmediatePropagation();
      if (!confirm('Cancelar esta atividade? Ela não entrará nas análises.')) return;
      button.disabled = true;
      actionRemote('cancel', active).then(refreshRemote).catch(error => { notice(error.message); refreshRemote().catch(() => {}); }).finally(() => { button.disabled = false; });
      return;
    }
  } else if (action === 'uncheck') {
    const selected = window.rotinaApp.tasks.find(item => item.id === window.rotinaApp.state.selected);
    const remote = selected && [...(remoteToday?.daily || []), ...(remoteToday?.weekly || [])].find(item => item.legacyId === selected.id);
    if (remote) {
      event.preventDefault(); event.stopImmediatePropagation(); button.disabled = true;
      const periodStart = remote.frequency === 'weekly' ? remoteToday.weekStart : remoteToday.date;
      api(`checklist/${encodeURIComponent(remote.id)}`, {method: 'PUT', idempotency: true,
        body: JSON.stringify({done: false, periodStart, expectedRevision: remote.checklistRevision || 0})
      }).then(refreshRemote).catch(error => { notice(error.message); refreshRemote().catch(() => {}); }).finally(() => { button.disabled = false; });
      return;
    }
  } else if (action === 'change-password') {
    event.preventDefault(); event.stopImmediatePropagation();
    const currentPassword = document.getElementById('current-password')?.value || '';
    const newPassword = document.getElementById('new-password')?.value || '';
    if (!csrfToken) { notice('Entre na conta para alterar a senha.'); return; }
    if (newPassword.length < 12) { notice('A nova senha precisa ter pelo menos 12 caracteres.'); return; }
    button.disabled = true;
    api('auth/change-password', {method: 'POST', body: JSON.stringify({currentPassword, newPassword})})
      .then(() => { document.getElementById('current-password').value = ''; document.getElementById('new-password').value = ''; notice('Senha atualizada.'); })
      .catch(error => notice(error.message))
      .finally(() => { button.disabled = false; });
    return;
  } else if (action === 'start-existing') {
    event.preventDefault(); event.stopImmediatePropagation();
    const current = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    const target = window.rotinaApp.tasks.find(item => item.id === document.getElementById('interrupt-task')?.value);
    if (!current || !target) { notice('Escolha uma tarefa válida para iniciar.'); return; }
    work = interruptRemote(current, target);
  } else if (action === 'pause-gap') {
    event.preventDefault(); event.stopImmediatePropagation();
    work = gapActionRemote(remoteTimer?.gap?.kind === 'gap_pause' ? 'resume' : 'pause');
  } else if (button.dataset.resume) {
    event.preventDefault(); event.stopImmediatePropagation();
    const target = window.rotinaApp.state.sessions.find(item => item.id === button.dataset.resume);
    if (!target) { notice('Essa tarefa não está mais disponível para retomada.'); return; }
    const current = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
    const suspendForeground = Boolean(current && current.id !== target.id);
    if (suspendForeground && !confirm(`Suspender “${current.title}” e retomar “${target.title}”?`)) return;
    work = actionRemote('resume', target, suspendForeground ? {suspendForeground: true, reason: `Retomar ${target.title}`} : {});
  }
  if (!work) return;
  event.preventDefault(); event.stopImmediatePropagation(); button.disabled = true;
  work.then(refreshRemote).catch(error => { notice(error.message); refreshRemote().catch(() => {}); }).finally(() => { button.disabled = false; });
}

document.addEventListener('click', handleRemoteClick, true);
document.addEventListener('change', event => {
  if (event.target.matches('[data-period]')) setTimeout(refreshRemoteAnalytics, 0);
}, true);
document.addEventListener('change', event => {
  const field = event.target.closest('[data-field]');
  if (!field || !csrfToken || !window.rotinaApp.state.activeId) return;
  const execution = window.rotinaApp.state.sessions.find(item => item.id === window.rotinaApp.state.activeId);
  if (!execution) return;
  event.preventDefault(); event.stopImmediatePropagation();
  const stairsInput = field.dataset.field === 'stairs' ? field : document.querySelector('[data-field="stairs"]');
  const effortInput = field.dataset.field === 'effort' ? field : document.querySelector('[data-field="effort"]');
  const parsedStairs = Number.parseInt(stairsInput?.value ?? '', 10);
  const stairs = Number.isFinite(parsedStairs) ? Math.max(0, parsedStairs) : null;
  const parsedEffort = Number.parseInt(effortInput?.value ?? '', 10);
  const effort = [1, 2, 3].includes(parsedEffort) ? parsedEffort : null;
  field.disabled = true;
  updateExecutionRemote(execution, stairs, effort).then(refreshRemote).catch(error => {
    notice(error.message); refreshRemote().catch(() => {});
  }).finally(() => { field.disabled = false; });
}, true);
window.addEventListener('focus', () => { if (csrfToken) refreshRemote().catch(() => notice('Sem conexão; dados podem estar desatualizados.')); });
window.addEventListener('online', () => { if (csrfToken) refreshRemote().catch(() => notice('Não foi possível sincronizar agora.')); });

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => navigator.serviceWorker.register('./service-worker.js').catch(() => {}));
}

(async () => {
  try {
    const me = await api('me');
    csrfToken = me.csrfToken;
    await refreshRemote();
  } catch (error) {
    if (error.message.includes('401') || error.message.includes('Entre na sua conta') || error.message.includes('Sessão expirada')) showLogin();
    else { showLogin(); notice('Não foi possível conectar ao servidor.'); }
  }
})();
