(() => {
  const form = document.getElementById('setup-form');
  const email = document.getElementById('setup-email');
  const password = document.getElementById('setup-password');
  const student = document.getElementById('setup-student');
  const button = document.getElementById('setup-submit');
  const error = document.getElementById('setup-error');
  const status = document.getElementById('setup-status');
  const MAX_PLAINTEXT_BYTES = 446; // RSA-OAEP with SHA-256 and a 4096-bit key
  const POLL_MS = 3000;
  const POLL_LIMIT_MS = 3 * 60 * 1000;
  const FAILURES = {
    wrong_login: 'That email or password was not accepted.',
    no_approved_student: 'This account has no approved student. Check the account in the bus portal.',
    student_not_matched: 'The child’s name didn’t match a student on this account. Check the spelling and try again.',
    try_later: 'There was a temporary problem checking the account. Please try again.',
  };
  let token = location.hash.slice(1);
  let publicKey = null;
  let polling = 0;
  // Keep the secret in this page's memory only, out of URLs and browser storage.
  history.replaceState(null, '', location.pathname);

  function show(message) { status.textContent = message; }
  function finish(message) {
    clearTimeout(polling);
    token = '';
    form.reset();
    form.hidden = true;
    show(message);
  }
  function expired() { finish('This link has expired or has already been used. Ask for a new setup link.'); }
  function tooMany() { finish('Too many attempts. Ask for a new setup link.'); }
  async function post(path, body) {
    const response = await fetch(path, {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* keep empty */ }
    return { response, data };
  }
  function toBase64(bytes) {
    let binary = '';
    for (const byte of new Uint8Array(bytes)) binary += String.fromCharCode(byte);
    return btoa(binary);
  }
  function attemptsNote(left) {
    return Number.isInteger(left) ? ` You have ${left} ${left === 1 ? 'try' : 'tries'} left.` : '';
  }
  function reopen(left) {
    form.hidden = false;
    button.disabled = false;
    password.value = '';
    password.focus();
    return attemptsNote(left);
  }

  function startPolling() {
    const started = Date.now();
    show('Checking the account. This can take a minute.');
    form.hidden = true;
    const tick = async () => {
      if (!token) return;
      try {
        const { response, data } = await post('/api/setup/status', { token });
        if (response.status === 410) return expired();
        if (response.ok) {
          if (data.status === 'connected') return finish('Connected. Bus arrival can now show where the bus is. You can close this page.');
          if (FAILURES[data.status]) {
            if (data.attemptsLeft === 0) return tooMany();
            const note = reopen(data.attemptsLeft);
            return show(FAILURES[data.status] + note);
          }
          if (data.status === 'waiting') return reopen();
        }
      } catch { /* try again below */ }
      if (Date.now() - started >= POLL_LIMIT_MS) {
        show('Still checking. You can close this page and reopen the link later to see the result.');
        return;
      }
      polling = setTimeout(tick, POLL_MS);
    };
    polling = setTimeout(tick, POLL_MS);
  }

  async function start() {
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
      token = '';
      show('This link is invalid. Ask for a new setup link.');
      return;
    }
    try {
      const { response, data } = await post('/api/setup/key', { token });
      if (response.status === 410) return expired();
      if (!response.ok || typeof data.publicKey !== 'string') throw new Error('key');
      const der = Uint8Array.from(atob(data.publicKey), (char) => char.charCodeAt(0));
      publicKey = await crypto.subtle.importKey('spki', der, { name: 'RSA-OAEP', hash: 'SHA-256' }, false, ['encrypt']);
      if (data.status === 'submitted' || data.status === 'checking') return startPolling();
      if (data.attemptsLeft === 0) return tooMany();
      form.hidden = false;
      if (FAILURES[data.status]) show(FAILURES[data.status] + attemptsNote(data.attemptsLeft));
    } catch {
      show('This page couldn’t get ready. Check your connection and reopen the link.');
    }
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    error.textContent = '';
    if (!publicKey || !token) return;
    const plaintext = new TextEncoder().encode(JSON.stringify({ v: 1, email: email.value.trim(), password: password.value, student: student.value.trim() }));
    if (plaintext.length > MAX_PLAINTEXT_BYTES) {
      error.textContent = 'The email, password and name together are too long. Shorten them and try again.';
      return;
    }
    button.disabled = true;
    try {
      const encrypted = await crypto.subtle.encrypt({ name: 'RSA-OAEP' }, publicKey, plaintext);
      const { response, data } = await post('/api/setup/submit', { token, ciphertext: toBase64(encrypted) });
      password.value = '';
      if (response.ok && data.status === 'submitted') return startPolling();
      if (response.status === 410) return expired();
      if (response.status === 429) return tooMany();
      if (response.status === 409) {
        show('A check is already running. Please wait.');
        return startPolling();
      }
      error.textContent = 'The details couldn’t be sent. Try again.';
    } catch {
      password.value = '';
      error.textContent = 'The details couldn’t be sent. Check your connection and try again.';
    }
    button.disabled = false;
  });

  start();
})();
