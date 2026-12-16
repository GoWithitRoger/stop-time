(() => {
  const form = document.getElementById('reset-form');
  const code = document.getElementById('new-code');
  const confirmCode = document.getElementById('confirm-code');
  const button = document.getElementById('reset-submit');
  const error = document.getElementById('reset-error');
  const status = document.getElementById('reset-status');
  let token = location.hash.slice(1);
  // Keep the secret in this page's memory only, out of URLs and browser storage.
  history.replaceState(null, '', location.pathname);
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
    token = '';
    status.textContent = 'This link is invalid. Ask for a new change-code link.';
    return;
  }
  form.hidden = false;
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    error.textContent = '';
    if (code.value.length < 16 || code.value.length > 256) {
      error.textContent = 'Use 16–256 characters for the shared code.';
      return;
    }
    if (code.value !== confirmCode.value) {
      error.textContent = 'The two codes don’t match. Try again.';
      return;
    }
    button.disabled = true;
    try {
      const response = await fetch('/api/access-reset', {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        referrerPolicy: 'no-referrer',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token, code: code.value, confirmCode: confirmCode.value }),
      });
      const data = await response.json();
      if (response.ok && data.changed === true) {
        token = '';
        form.reset();
        form.hidden = true;
        status.textContent =
          'The shared code has changed. Sign in with the new code, then re-enable alerts on each device.';
      } else if (response.status === 410) {
        token = '';
        form.reset();
        form.hidden = true;
        status.textContent = 'This link has expired or has already been used. Ask for a new change-code link.';
      } else if (data.error === 'unchanged_code') {
        error.textContent = 'Choose a different shared code.';
      } else if (data.error === 'invalid_code') {
        error.textContent = 'Use 16–256 characters and enter the same code in both fields.';
      } else {
        error.textContent = 'The code couldn’t be changed. Try again.';
      }
    } catch {
      error.textContent = 'The code couldn’t be changed. Check your connection and try again.';
    } finally {
      button.disabled = false;
    }
  });
})();
