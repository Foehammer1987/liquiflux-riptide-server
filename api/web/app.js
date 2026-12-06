'use strict';
// The sign-in page. Same flow as Seerr: we get a PIN from plex.tv through our server, you
// approve it on Plex's own page, and the server swaps it for a session cookie. Your Plex
// token never reaches this page.
(function () {
  const $ = (id) => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const err = (msg) => { $('error').textContent = msg || ''; show('error', !!msg); };

  async function api(method, path, body, raw) {
    const opts = { method, credentials: 'same-origin', headers: {} };
    if (body !== undefined && !raw) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
    if (raw) { opts.headers['Content-Type'] = 'application/zip'; opts.body = body; }
    const r = await fetch(path, opts);
    let j = {};
    try { j = await r.json(); } catch (_) { /* empty */ }
    if (!r.ok) { const e = new Error(j.error || ('HTTP ' + r.status)); e.status = r.status; throw e; }
    return j;
  }

  function text(dl, k, v) {
    const dt = document.createElement('dt'); dt.textContent = k;
    const dd = document.createElement('dd'); dd.textContent = v;
    dl.append(dt, dd);
  }

  async function loadStatus() {
    try {
      const s = await api('GET', '/api/v1/status');
      const dl = $('status'); dl.replaceChildren();
      text(dl, 'Timelines', String(s.timelines));
      const sc = s.scanner || {};
      text(dl, 'Scanner', sc.state || 'not reporting');
      if (sc.gpu) text(dl, 'GPU', sc.gpu);
      if (sc.lastRun) text(dl, 'Last check', sc.lastRun);
      if (sc.lastScanned) text(dl, 'Last scanned', sc.lastScanned);
      if (sc.queue !== undefined) text(dl, 'Waiting to scan', String(sc.queue));
      if (sc.message) text(dl, 'Note', sc.message);
      showSettings(sc.settings);
      show('owner', true);
    } catch (e) {
      // 404 here: we're on the public port, which has no admin pages.
      show('owner', false);
      if (e.status === 403) err(e.message); // owner features need PLEX_SERVER_ID
    }
  }

  let current = null;
  const pad = (n) => String(n).padStart(2, '0');
  function showSettings(st) {
    if (!st) { show('scan-toggle', false); show('scan-settings', false); return; }
    current = st;
    show('scan-toggle', true); show('scan-settings', true);
    $('scan-toggle').textContent = st.scanning ? 'Pause scanning' : 'Start scanning';
    $('scan-note').textContent = st.scanning
      ? 'New and unscanned films are scanned automatically.'
      : 'Waiting for you: upload a pack below, or start scanning your library.';
    if (document.activeElement && $('settings-form').contains(document.activeElement)) return;
    $('set-workers').value = st.workers; $('set-readers').value = st.readers;
    $('set-batch').value = st.batch; $('set-interval').value = st.intervalMin;
    const any = !st.hours;
    $('set-anytime').checked = any; show('hours-row', !any);
    const [a, b] = any ? [1, 7] : st.hours.split('-').map(Number);
    $('set-from').value = a; $('set-to').value = b;
  }
  $('set-anytime').addEventListener('change', () => show('hours-row', !$('set-anytime').checked));

  async function sendSettings(body, note) {
    $('settings-state').textContent = '';
    try {
      await api('POST', '/api/v1/admin/settings', body);
      $('settings-state').textContent = note;
      setTimeout(loadStatus, 35000);
    } catch (e) { $('settings-state').textContent = e.message; $('scan-settings').open = true; }
  }
  $('scan-toggle').addEventListener('click', () => {
    if (!current) return;
    const on = !current.scanning;
    sendSettings({ scanning: on }, on ? 'Starting within a minute.' : 'Pausing after the films being scanned now.');
    current.scanning = on; showSettings(current);
  });
  $('settings-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const n = (id) => Number($(id).value);
    const hours = $('set-anytime').checked ? '' : pad(n('set-from')) + '-' + pad(n('set-to'));
    sendSettings({ workers: n('set-workers'), readers: n('set-readers'), batch: n('set-batch'), intervalMin: n('set-interval'), hours },
      'Saved; the scanner applies it within a minute.');
  });

  async function refresh() {
    err('');
    try {
      const me = await api('GET', '/api/v1/me');
      $('who').textContent = me.user.username || 'Plex user';
      $('addr').textContent = location.origin;
      show('signed-out', false); show('signed-in', true);
      if (me.user.owner) loadStatus();
    } catch (e) {
      show('signed-in', false); show('owner', false); show('signed-out', true);
    }
  }

  let polling = null;
  $('signin').addEventListener('click', async () => {
    err('');
    // Open the window first, in the click, so pop-up blockers allow it.
    const w = window.open('about:blank', 'plexauth', 'width=600,height=720');
    try {
      const p = await api('POST', '/api/v1/auth/pin', {});
      if (w) w.location.href = p.authUrl; else window.open(p.authUrl, '_blank', 'noopener');
      $('pin-link').href = p.authUrl;
      show('pin-wait', true);
      $('signin').disabled = true;
      const started = Date.now();
      clearInterval(polling);
      polling = setInterval(async () => {
        if (Date.now() - started > 9 * 60 * 1000) { clearInterval(polling); $('signin').disabled = false; show('pin-wait', false); err('Sign-in timed out. Try again.'); return; }
        try {
          const r = await api('POST', '/api/v1/auth/pin/check', {});
          if (r.done) {
            clearInterval(polling); show('pin-wait', false); $('signin').disabled = false;
            try { if (w) w.close(); } catch (_) { /* cross-origin */ }
            refresh();
          }
        } catch (e) {
          if (e.status === 429 || e.status === 503) return;
          clearInterval(polling); show('pin-wait', false); $('signin').disabled = false; err(e.message);
        }
      }, 2000);
    } catch (e) {
      if (w) w.close();
      err(e.message);
    }
  });

  $('signout').addEventListener('click', async () => {
    try { await api('POST', '/api/v1/auth/logout', {}); } catch (_) { /* fine */ }
    refresh();
  });

  $('upload').addEventListener('click', async () => {
    const f = $('pack').files[0];
    if (!f) return;
    $('upload').disabled = true;
    $('upload-state').textContent = 'Uploading ' + f.name + '...';
    try {
      const r = await api('POST', '/api/v1/admin/import', f, true);
      const id = r.id;
      const poll = setInterval(async () => {
        try {
          const s = await api('GET', '/api/v1/admin/import/' + id);
          $('upload-state').textContent = s.state === 'failed' ? 'Import failed: ' + (s.error || 'see the scanner log') : s.state === 'done' ? 'Imported.' : 'Import ' + s.state + '...';
          if (s.state === 'done' || s.state === 'failed') { clearInterval(poll); $('upload').disabled = false; loadStatus(); }
        } catch (e) { clearInterval(poll); $('upload').disabled = false; $('upload-state').textContent = e.message; }
      }, 3000);
    } catch (e) {
      $('upload').disabled = false;
      $('upload-state').textContent = e.message;
    }
  });

  refresh();
})();
