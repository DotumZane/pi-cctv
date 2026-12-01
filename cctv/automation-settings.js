(() => {
  const tabs = document.querySelector('#view-system .system-settings-tabs');
  const shell = document.querySelector('#view-system .system-settings-shell');
  if (!tabs || !shell || typeof validSystemTabs === 'undefined') return;

  const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const TASKS = [
    ['agent', 'Pi CCTV software', 'Updates each online Pi’s CCTV agent, one Pi at a time.'],
    ['pi_os', 'Pi OS packages', 'Installs Debian and Raspberry Pi OS package updates on Pis with the current agent. Pis do not reboot.'],
    ['ubuntu', 'Ubuntu server packages', 'Installs Ubuntu package updates on the server. The server does not reboot.'],
    ['server', 'Server software', 'Updates and rebuilds this dashboard last. The dashboard and live views drop out for a minute or two.'],
  ];
  const EVENTS = [
    ['device_offline', 'A Pi goes offline or comes back', 'Sent after the offline delay below.'],
    ['recording', 'Recording problems', 'Recorder stopped, storage unavailable, or the free-space reserve reached.'],
    ['updates', 'Automatic update results', 'When a scheduled or manual automatic update run finishes.'],
    ['daily_summary', 'Daily summary', 'One email a day with Pi, recording, and update status.'],
  ];
  const browserZone = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; } })();
  const zones = (() => { try { return Intl.supportedValuesOf('timeZone'); } catch { return []; } })();
  const zoneOptions = selected => {
    const list = [...new Set(['UTC', ...zones, selected].filter(Boolean))];
    return list.map(zone => `<option value="${esc(zone)}"${zone === selected ? ' selected' : ''}>${esc(zone.replace(/_/g, ' '))}</option>`).join('');
  };
  const when = value => {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? esc(value) : esc(date.toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}));
  };
  const stateLabel = state => ({succeeded: 'Succeeded', failed: 'Failed', running: 'Running', waiting: 'Waiting', skipped: 'Skipped', requested: 'Requested', waiting_server: 'Waiting for server update'}[state] || state || '—');

  const style = document.createElement('style');
  style.textContent = '.automation-form{display:grid;gap:16px;margin-top:14px}.automation-form fieldset{margin:0;padding:0;border:0;min-width:0}.automation-form legend{margin-bottom:8px;color:var(--muted);font-size:.78rem;font-weight:700}.automation-toggle{display:flex!important;align-items:center;gap:9px;font-weight:700}.automation-days{display:flex;flex-wrap:wrap;gap:6px}.automation-days label{display:inline-flex;align-items:center;gap:6px;padding:7px 11px;border:1px solid var(--line);border-radius:999px;background:var(--bg);font-size:.85rem;font-weight:650;cursor:pointer}.automation-days label:has(input:checked){border-color:var(--accent);background:color-mix(in srgb,var(--accent) 16%,transparent)}.automation-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px}.automation-row label{display:grid;gap:6px;color:var(--muted);font-size:.78rem;font-weight:700}.automation-row input,.automation-row select,.automation-row textarea{width:100%;box-sizing:border-box}.automation-row textarea{min-height:64px;resize:vertical;font:inherit;font-size:.9rem;font-weight:600;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 10px}.automation-wide{grid-column:1/-1}.automation-checks{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:8px}.automation-checks label{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;align-items:start;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg);font-weight:700;cursor:pointer}.automation-checks label input{margin-top:3px;grid-row:span 2}.automation-checks label small{color:var(--muted);font-weight:500;line-height:1.4}.automation-checks label.unavailable{opacity:.55;cursor:not-allowed}.automation-status{margin-top:14px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--bg);font-size:.88rem;line-height:1.5}.automation-status ul{margin:6px 0 0;padding-left:18px}.automation-status .succeeded{color:var(--good)}.automation-status .failed{color:var(--bad)}.automation-status .error{color:var(--bad)}#system-panel-automation{display:grid;gap:18px;padding:0;border:0;background:transparent;box-shadow:none}#system-panel-automation>section{margin:0}';
  document.head.appendChild(style);

  tabs.insertAdjacentHTML('beforeend', '<button type="button" role="tab" id="system-tab-automation" aria-selected="false" aria-controls="system-panel-automation" data-system-tab="automation" tabindex="-1">Automation</button>');
  shell.insertAdjacentHTML('beforeend', `<div id="system-panel-automation" role="tabpanel" aria-labelledby="system-tab-automation" data-system-tab-panel="automation" hidden>
    <section class="system-settings-section" id="auto-update-section">
      <div class="panel-head"><div><h2>Automatic updates</h2><span class="notice">Choose when updates run. Pis update one at a time; nothing reboots automatically.</span></div><button class="ghost" type="button" onclick="loadAutomationSettings()">Refresh</button></div>
      <form id="auto-update-form" class="automation-form"><p class="notice">Loading…</p></form>
      <div id="auto-update-status" class="automation-status" aria-live="polite"></div>
    </section>
    <section class="system-settings-section" id="email-section">
      <div class="panel-head"><div><h2>Email notifications</h2><span class="notice">Send alerts through your SMTP mail server. The saved password is never shown.</span></div></div>
      <form id="email-form" class="automation-form" autocomplete="off"><p class="notice">Loading…</p></form>
      <div id="email-status" class="automation-status" aria-live="polite"></div>
    </section>
  </div>`);
  validSystemTabs.push('automation');
  const tabButton = document.querySelector('#system-tab-automation');
  const buttons = () => [...document.querySelectorAll('#view-system [data-system-tab]')];
  tabButton.addEventListener('click', () => { selectSystemTab('automation'); loadAutomationSettings(); });
  // Arrow, Home, and End keys move across every tab, including this added one.
  buttons().forEach(button => button.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const list = buttons(), current = list.indexOf(button);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? list.length - 1 : (current + (event.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length;
    list[next].focus();
    list[next].click();
  }, true));

  let updateState = null, emailState = null, pollTimer = null;

  function renderUpdateForm(data) {
    const schedule = data.schedule, available = data.available || {};
    const zone = schedule.enabled || schedule.timezone !== 'UTC' ? schedule.timezone : browserZone;
    document.querySelector('#auto-update-form').innerHTML = `
      <label class="automation-toggle"><input type="checkbox" name="enabled"${schedule.enabled ? ' checked' : ''}> Turn on automatic updates</label>
      <fieldset><legend>Days</legend><div class="automation-days">${DAYS.map((day, index) => `<label><input type="checkbox" name="day" value="${index}"${schedule.days.includes(index) ? ' checked' : ''}> ${day}</label>`).join('')}</div></fieldset>
      <div class="automation-row"><label>Start time<input type="time" name="time" value="${esc(schedule.time)}" required></label><label>Time zone<select name="timezone">${zoneOptions(zone)}</select></label></div>
      <fieldset><legend>Updates to run, in this order</legend><div class="automation-checks">${TASKS.map(([key, label, help]) => {
        const ok = available[key] !== false;
        return `<label class="${ok ? '' : 'unavailable'}"><input type="checkbox" name="task" value="${key}"${schedule.tasks[key] && ok ? ' checked' : ''}${ok ? '' : ' disabled'}> ${esc(label)}<small>${esc(ok ? help : 'Install the server update helper to use this option.')}</small></label>`;
      }).join('')}</div></fieldset>
      <div class="system-settings-actions"><button class="primary" type="submit">Save schedule</button><button class="ghost" type="button" id="auto-update-run"${data.running ? ' disabled' : ''}>Run selected updates now</button><span id="auto-update-message" class="notice" role="status" aria-live="polite"></span></div>`;
    document.querySelector('#auto-update-run').onclick = runAutomaticUpdates;
  }

  function renderUpdateStatus(data) {
    const run = data.last_run;
    const next = data.schedule.enabled ? (data.next_run ? `Next run: <strong>${when(data.next_run)}</strong>` : 'No upcoming run.') : 'Automatic updates are off.';
    let last = '<div>No automatic update has run yet.</div>';
    if (run) {
      last = `<div>Last run: <strong class="${esc(run.state)}">${esc(stateLabel(run.state))}</strong> · ${run.trigger === 'schedule' ? 'scheduled' : 'started manually'} · ${when(run.started_at)}${run.finished_at ? ` – ${when(run.finished_at)}` : ''}</div>
        <ul>${(run.steps || []).map(step => `<li>${esc(step.label)}: <span class="${esc(step.state)}">${esc(stateLabel(step.state))}</span>${step.message ? ` — ${esc(step.message)}` : ''}</li>`).join('')}</ul>${run.error ? `<div class="error">${esc(run.error)}</div>` : ''}`;
    }
    document.querySelector('#auto-update-status').innerHTML = `<div>${next}</div>${last}`;
  }

  function renderEmailForm(data) {
    const settings = data.settings;
    const zone = settings.enabled || settings.timezone !== 'UTC' ? settings.timezone : browserZone;
    document.querySelector('#email-form').innerHTML = `
      <label class="automation-toggle"><input type="checkbox" name="enabled"${settings.enabled ? ' checked' : ''}> Turn on email notifications</label>
      <div class="automation-row">
        <label>SMTP server<input name="smtp_host" value="${esc(settings.smtp_host)}" placeholder="smtp.example.com" autocapitalize="none" spellcheck="false"></label>
        <label>Port<input name="smtp_port" type="number" min="1" max="65535" value="${esc(settings.smtp_port)}"></label>
        <label>Security<select name="security"><option value="starttls"${settings.security === 'starttls' ? ' selected' : ''}>STARTTLS (port 587)</option><option value="ssl"${settings.security === 'ssl' ? ' selected' : ''}>SSL/TLS (port 465)</option><option value="none"${settings.security === 'none' ? ' selected' : ''}>None (local relay only)</option></select></label>
      </div>
      <div class="automation-row">
        <label>Username<input name="username" value="${esc(settings.username)}" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="Optional"></label>
        <label>Password<input name="password" type="password" autocomplete="new-password" placeholder="${settings.password_configured ? 'Leave blank to keep current password' : 'Optional'}"></label>
        <label>From address<input name="sender" type="email" value="${esc(settings.sender)}" placeholder="cctv@example.com" autocapitalize="none"></label>
      </div>
      <div class="automation-row"><label class="automation-wide">Recipients<textarea name="recipients" placeholder="One address per line, or separated by commas" autocapitalize="none" spellcheck="false">${esc(settings.recipients.join('\n'))}</textarea></label></div>
      <fieldset><legend>Send an email when</legend><div class="automation-checks">${EVENTS.map(([key, label, help]) => `<label><input type="checkbox" name="event" value="${key}"${settings.events[key] ? ' checked' : ''}> ${esc(label)}<small>${esc(help)}</small></label>`).join('')}</div></fieldset>
      <div class="automation-row">
        <label>Offline delay (minutes)<input name="offline_minutes" type="number" min="1" max="1440" value="${esc(settings.offline_minutes)}"></label>
        <label>Daily summary time<input name="summary_time" type="time" value="${esc(settings.summary_time)}"></label>
        <label>Time zone<select name="timezone">${zoneOptions(zone)}</select></label>
      </div>
      <div class="system-settings-actions"><button class="primary" type="submit">Save email settings</button><button class="ghost" type="button" id="email-test">Send test email</button><span id="email-message" class="notice" role="status" aria-live="polite"></span></div>`;
    const form = document.querySelector('#email-form');
    form.security.onchange = () => { const port = {starttls: 587, ssl: 465, none: 25}[form.security.value]; if ([25, 465, 587].includes(Number(form.smtp_port.value))) form.smtp_port.value = port; };
    document.querySelector('#email-test').onclick = sendTestEmail;
  }

  function renderEmailStatus(data) {
    const parts = [];
    parts.push(data.settings.enabled ? 'Email notifications are on.' : 'Email notifications are off.');
    if (data.last_sent_at) parts.push(`Last email: <strong>${esc(data.last_subject || 'notification')}</strong> · ${when(data.last_sent_at)}`);
    if (data.last_error) parts.push(`<span class="error">Last send failed ${when(data.last_error_at)}: ${esc(data.last_error)}</span>`);
    document.querySelector('#email-status').innerHTML = parts.map(part => `<div>${part}</div>`).join('');
  }

  function schedulePayload() {
    const form = document.querySelector('#auto-update-form');
    const tasks = Object.fromEntries(TASKS.map(([key]) => [key, false]));
    form.querySelectorAll('input[name=task]:checked').forEach(input => { tasks[input.value] = true; });
    return {
      enabled: form.enabled.checked,
      days: [...form.querySelectorAll('input[name=day]:checked')].map(input => Number(input.value)),
      time: form.time.value,
      timezone: form.timezone.value,
      tasks,
    };
  }

  function emailPayload() {
    const form = document.querySelector('#email-form');
    const events = Object.fromEntries(EVENTS.map(([key]) => [key, false]));
    form.querySelectorAll('input[name=event]:checked').forEach(input => { events[input.value] = true; });
    return {
      enabled: form.enabled.checked,
      smtp_host: form.smtp_host.value.trim(),
      smtp_port: Number(form.smtp_port.value),
      security: form.security.value,
      username: form.username.value.trim(),
      password: form.password.value,
      sender: form.sender.value.trim(),
      recipients: form.recipients.value,
      events,
      offline_minutes: Number(form.offline_minutes.value),
      summary_time: form.summary_time.value,
      timezone: form.timezone.value,
    };
  }

  async function request(path, options = {}) {
    const response = await api(path, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  }

  function pollWhileRunning() {
    clearTimeout(pollTimer);
    if (!updateState?.running || !document.querySelector('#view-system.active') || document.querySelector('#system-panel-automation').hidden) return;
    pollTimer = setTimeout(async () => {
      try {
        updateState = await request('/api/automation/updates');
        renderUpdateStatus(updateState);
        const run = document.querySelector('#auto-update-run');
        if (run) run.disabled = updateState.running;
      } catch {}
      pollWhileRunning();
    }, 5000);
  }

  window.loadAutomationSettings = async function loadAutomationSettings() {
    if (authUi.user && authUi.user.role !== 'admin') {
      document.querySelector('#auto-update-form').innerHTML = '<p class="notice">Only administrators can change automation settings.</p>';
      document.querySelector('#email-form').innerHTML = '';
      return;
    }
    try {
      [updateState, emailState] = await Promise.all([request('/api/automation/updates'), request('/api/notifications/email')]);
      renderUpdateForm(updateState);
      renderUpdateStatus(updateState);
      renderEmailForm(emailState);
      renderEmailStatus(emailState);
      pollWhileRunning();
    } catch (error) {
      document.querySelector('#auto-update-form').innerHTML = `<p class="notice">${esc(error.message)}</p>`;
    }
  };

  async function runAutomaticUpdates() {
    const message = document.querySelector('#auto-update-message');
    const selected = TASKS.filter(([key]) => updateState?.schedule.tasks[key]).map(([, label]) => label);
    if (!selected.length) { message.textContent = 'Save a schedule with at least one update selected first.'; return; }
    if (!confirm(`Run these saved updates now?\n\n${selected.join('\n')}`)) return;
    message.textContent = 'Starting…';
    try {
      await request('/api/automation/updates/run', {method: 'POST'});
      message.textContent = 'Update run started.';
      updateState = await request('/api/automation/updates');
      renderUpdateStatus(updateState);
      document.querySelector('#auto-update-run').disabled = true;
      pollWhileRunning();
    } catch (error) {
      message.textContent = error.message;
    }
  }

  async function sendTestEmail() {
    const message = document.querySelector('#email-message');
    const button = document.querySelector('#email-test');
    button.disabled = true;
    message.textContent = 'Sending test email…';
    try {
      const result = await request('/api/notifications/email/test', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(emailPayload())});
      message.textContent = `Test email sent to ${result.recipients.join(', ')}.`;
    } catch (error) {
      message.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  document.addEventListener('submit', async event => {
    if (event.target.id === 'auto-update-form') {
      event.preventDefault();
      const message = document.querySelector('#auto-update-message');
      message.textContent = 'Saving…';
      try {
        updateState = await request('/api/automation/updates', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(schedulePayload())});
        renderUpdateForm(updateState);
        renderUpdateStatus(updateState);
        document.querySelector('#auto-update-message').textContent = 'Schedule saved.';
      } catch (error) {
        message.textContent = error.message;
      }
    } else if (event.target.id === 'email-form') {
      event.preventDefault();
      const message = document.querySelector('#email-message');
      message.textContent = 'Saving…';
      try {
        emailState = await request('/api/notifications/email', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(emailPayload())});
        renderEmailForm(emailState);
        renderEmailStatus(emailState);
        document.querySelector('#email-message').textContent = 'Email settings saved.';
      } catch (error) {
        message.textContent = error.message;
      }
    }
  });

  if (localStorage.getItem('cctvSystemTab') === 'automation') {
    selectSystemTab('automation', false);
    if (authUi.user) loadAutomationSettings();
  }
  const originalLoadSystemSettings = window.loadSystemSettings;
  if (typeof originalLoadSystemSettings === 'function') {
    window.loadSystemSettings = async function loadSystemSettingsWithAutomation(...args) {
      const result = await originalLoadSystemSettings.apply(this, args);
      if (!document.querySelector('#system-panel-automation').hidden) loadAutomationSettings();
      return result;
    };
  }
})();
