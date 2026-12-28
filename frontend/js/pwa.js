const API_ROOT = (() => {
  let base = window.location.href;
  if (!base.endsWith('/')) base += '/';
  return new URL('api/v1/', base);
})();
let csrfToken = '';
let remoteToday = null;
let remoteTimer = null;
let serverEpoch = Date.now();
let monotonicBase = performance.now();
window.rotinaNow = () => serverEpoch + performance.now() - monotonicBase;

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body) headers.set('Content-Type', 'application/json');
  if (csrfToken && !['GET', 'HEAD'].includes((options.method || 'GET').toUpperCase())) {
    headers.set('X-CSRF-Token', csrfToken);
  }
  if (options.idempotency) headers.set('Idempotency-Key', crypto.randomUUID());
  const response = await fetch(new URL(path.replace(/^\//, ''), API_ROOT), {
    ...options, headers, credentials: 'same-origin', cache: 'no-store'
  });
  const data = response.status === 204 ? {} : await response.json().catch(() => ({}));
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
  const intro = document.createElement('p'); intro.textContent = 'Entre para acessar a rotina da sua casa.';
  const login = document.createElement('input'); login.name = 'login'; login.autocomplete = 'username'; login.required = true; login.placeholder = 'Usuário'; login.setAttribute('aria-label', 'Usuário');
  const password = document.createElement('input'); password.name = 'password'; password.type = 'password'; password.autocomplete = 'current-password'; password.required = true; password.placeholder = 'Senha'; password.setAttribute('aria-label', 'Senha');
  const button = document.createElement('button'); button.type = 'submit'; button.textContent = 'Entrar';
  const localButton = document.createElement('button'); localButton.type = 'button'; localButton.textContent = 'Usar só neste dispositivo'; localButton.style.cssText = 'padding:12px;border:1px solid #687a57;border-radius:10px;background:white;color:#40513b;font:600 14px system-ui';
  localButton.addEventListener('click', () => { cover.remove(); notice('Modo local: os dados ficam neste dispositivo e ainda não sincronizam.'); });
  const status = document.createElement('p'); status.setAttribute('role', 'alert'); status.style.color = '#a32';
  for (const input of [login, password]) input.style.cssText = 'padding:13px;border:1px solid #ccc;border-radius:10px;font:inherit';
  button.style.cssText = 'padding:14px;border:0;border-radius:10px;background:#687a57;color:white;font:700 16px system-ui';
  card.append(title, intro, login, password, button, localButton, status); cover.append(card); document.body.append(cover);
  card.addEventListener('submit', async event => {
    event.preventDefault(); button.disabled = true; status.textContent = '';
    try {
      const result = await api('auth/login', {method: 'POST', body: JSON.stringify({login: login.value, password: password.value})});
      csrfToken = result.csrfToken;
      await refreshRemote();
      cover.remove();
      notice('Sessão iniciada.');
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  });
  login.focus();
}

async function refreshRemote() {
  const [today, timer] = await Promise.all([api('today'), api('timer')]);
  remoteToday = today; remoteTimer = timer;
  serverEpoch = Date.parse(today.serverNow); monotonicBase = performance.now();
  window.rotinaApp.applyRemote(today, timer);
}

async function startRemote(task, customTitle = null) {
  const result = await api('executions', {
    method: 'POST', idempotency: true,
    body: JSON.stringify({taskId: task?.apiId || null, customTitle, expectedRevision: window.rotinaApp.state.revision || 0})
  });
  window.rotinaApp.setExecution(result, task);
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
}

async function actionRemote(action, execution) {
  const result = await api(`executions/${encodeURIComponent(execution.id)}/${action}`, {
    method: 'POST', idempotency: true,
    body: JSON.stringify({expectedRevision: window.rotinaApp.state.revision || 0})
  });
  window.rotinaApp.applyAction(result, action);
  serverEpoch = Date.parse(result.serverNow); monotonicBase = performance.now();
}

function handleRemoteClick(event) {
  const button = event.target.closest('button');
  if (!button || !csrfToken) return;
  const action = button.dataset.action;
  const task = button.dataset.start ? window.rotinaApp.tasks.find(item => item.id === button.dataset.start) : null;
  let work = null;
  if (task) work = startRemote(task);
  else if (action === 'start-custom') {
    const name = document.getElementById('custom-name')?.value.trim();
    if (!name) return;
    work = startRemote(null, name);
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
    event.preventDefault(); event.stopImmediatePropagation(); notice('Interrupção de tarefas ainda não está disponível nesta versão.'); return;
  } else if (button.dataset.resume) {
    event.preventDefault(); event.stopImmediatePropagation(); notice('Retomada de tarefas suspensas ainda não está disponível nesta versão.'); return;
  }
  if (!work) return;
  event.preventDefault(); event.stopImmediatePropagation(); button.disabled = true;
  work.then(refreshRemote).catch(error => { notice(error.message); refreshRemote().catch(() => {}); }).finally(() => { button.disabled = false; });
}

document.addEventListener('click', handleRemoteClick, true);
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
