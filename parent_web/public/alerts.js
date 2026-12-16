(() => {
  const $ = (id) => document.getElementById(id);
  const kinds = [
    'afternoon_school_departure',
    'morning_previous_stop_arrival',
    'morning_previous_stop_departure',
    'morning_scheduled_reminder',
    'afternoon_scheduled_reminder',
  ];
  if (!$('alerts-toggle')) return;
  let registration = null,
    subscription = null,
    config = null,
    enrolled = false,
    busy = false;
  const iOS =
    /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const standalone =
    navigator.standalone === true || window.matchMedia?.('(display-mode: standalone)').matches === true;
  const installNeeded = iOS && !standalone;
  const supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  const registrationPromise =
    'serviceWorker' in navigator
      ? navigator.serviceWorker.register('/sw.js', { scope: '/', updateViaCache: 'none' }).catch(() => null)
      : Promise.resolve(null);
  const message = (text) => {
    $('alerts-status').textContent = text;
  };
  // An older server knows three preferences; do not submit unknown additions.
  const preferences = () =>
    Object.fromEntries(
      kinds
        .filter((kind) => Object.hasOwn(config?.alertAvailability || {}, kind))
        .map((kind) => [kind, !$(kind).disabled && $(kind).checked]),
    );
  const selected = () => Object.values(preferences()).some(Boolean);
  function buttons() {
    for (const kind of kinds) $(kind).disabled = busy || !config?.alertAvailability?.[kind];
    $('alerts-enable').hidden = enrolled;
    $('alerts-enable').disabled =
      busy ||
      !supported ||
      installNeeded ||
      (supported && Notification.permission === 'denied') ||
      !config?.available ||
      !selected();
    $('alerts-save').hidden = !enrolled;
    $('alerts-save').disabled = busy || !selected();
    $('alerts-test').hidden = !enrolled;
    $('alerts-disable').hidden = !subscription;
    $('alerts-test').disabled = busy;
    $('alerts-disable').disabled = busy;
  }
  function availability() {
    $('alerts-install').hidden = !installNeeded;
    $('alerts-intro').textContent = enrolled
      ? 'Alerts are on for this device. They stay on until you turn them off, including after signing out.'
      : 'Optional notifications on this device. Choose the alerts you want.';
    $('alerts-availability').textContent = !config?.available
      ? 'Alerts are temporarily unavailable.'
      : !config.alertAvailability.morning_previous_stop_arrival ||
          !config.alertAvailability.morning_previous_stop_departure
        ? 'Morning stop alerts aren’t available yet.'
        : '';
    const permission = supported ? Notification.permission : 'unsupported';
    const permissionText = {
      granted: 'Browser notification permission: Allowed on this device.',
      default: 'Browser notification permission: Not decided yet.',
      denied:
        'Browser notification permission: Blocked. Change this in browser or device settings before enabling alerts.',
      unsupported: 'Browser notification permission: Not supported here.',
    };
    $('alerts-permission').textContent = permissionText[permission] || 'Browser notification permission: Unavailable.';
    if (!supported && !installNeeded)
      message('This browser does not support these alerts. Try Safari on iPhone or Chrome on Android.');
    buttons();
  }
  async function api(path, method = 'GET', body) {
    const response = await fetch(path, {
      method,
      credentials: 'same-origin',
      cache: 'no-store',
      signal: AbortSignal.timeout(10000),
      ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    });
    const data = await response.json();
    if (response.status === 401) {
      document.dispatchEvent(new Event('arrival-session-expired'));
      throw new Error('Sign in again to manage alerts.');
    }
    if (!response.ok) {
      const messages = {
        device_limit: 'This bus has reached its device limit.',
        alert_unavailable: 'That alert isn’t available yet.',
        invalid_subscription: 'This browser’s notification service is not supported.',
        push_unavailable: 'Alerts are temporarily unavailable.',
      };
      throw new Error(
        messages[data.error] ||
          (response.status === 429
            ? 'Wait a minute before sending another test.'
            : 'Could not update alerts. Please try again.'),
      );
    }
    return data;
  }
  async function load() {
    if (busy) return;
    busy = true;
    buttons();
    message('');
    try {
      registration = await registrationPromise;
      subscription = supported && registration ? await registration.pushManager.getSubscription() : null;
      config = await api('/api/push/config');
      const own =
        subscription && config.available
          ? await api('/api/push/lookup', 'POST', { endpoint: subscription.endpoint })
          : { subscribed: false };
      enrolled = own.subscribed;
      for (const kind of kinds) $(kind).checked = own.preferences?.[kind] === true;
      if (subscription && !enrolled)
        message('Alerts are off. Select your choices and enable them again on this device.');
    } catch (error) {
      message(error.message);
    } finally {
      busy = false;
      availability();
    }
  }
  function applicationKey(value) {
    const binary = atob(value.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((value.length + 3) % 4));
    return Uint8Array.from(binary, (char) => char.charCodeAt(0));
  }
  $('alerts-toggle').addEventListener('click', () => {
    const opening = $('alerts-settings').hidden;
    $('alerts-settings').hidden = !opening;
    $('alerts-toggle').setAttribute('aria-expanded', String(opening));
    if (opening) load();
  });
  for (const kind of kinds) $(kind).addEventListener('change', buttons);
  $('alerts-enable').addEventListener('click', async () => {
    if (busy || !supported || installNeeded || !config?.available || !selected()) return;
    // This call must occur in the tap itself, before any await (especially iOS).
    let permission;
    try {
      permission = Notification.requestPermission();
    } catch {
      message('Could not request permission. Check your device or browser settings.');
      return;
    }
    const choice = preferences();
    busy = true;
    buttons();
    message('');
    let created = false;
    try {
      if ((await permission) !== 'granted') {
        message('Permission was not granted. You can change it in your device or browser settings.');
        return;
      }
      registration = await registrationPromise;
      if (!registration) throw new Error('Could not prepare notifications. Please try again.');
      subscription = await registration.pushManager.getSubscription();
      if (!subscription) {
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: applicationKey(config.publicKey),
        });
        created = true;
      }
      await api('/api/push/subscription', 'POST', { subscription: subscription.toJSON(), preferences: choice });
      enrolled = true;
      message('Alerts enabled on this device.');
    } catch (error) {
      if (created && subscription) {
        await subscription.unsubscribe().catch(() => {});
        subscription = null;
      }
      message(error.message);
    } finally {
      busy = false;
      availability();
    }
  });
  $('alerts-save').addEventListener('click', async () => {
    if (busy || !subscription || !selected()) return;
    const choice = preferences();
    busy = true;
    buttons();
    try {
      await api('/api/push/subscription', 'POST', { subscription: subscription.toJSON(), preferences: choice });
      message('Choices saved on this device.');
    } catch (error) {
      message(error.message);
    } finally {
      busy = false;
      buttons();
    }
  });
  $('alerts-test').addEventListener('click', async () => {
    if (busy || !subscription) return;
    busy = true;
    buttons();
    try {
      await api('/api/push/test', 'POST', { endpoint: subscription.endpoint });
      message('Test sent. Check your notifications. Delivery depends on device settings.');
    } catch (error) {
      message(error.message);
    } finally {
      busy = false;
      buttons();
    }
  });
  $('alerts-disable').addEventListener('click', async () => {
    if (busy || !subscription) return;
    busy = true;
    buttons();
    const endpoint = subscription.endpoint;
    let locallyOff = false,
      serverOff = false;
    try {
      locallyOff = await subscription.unsubscribe();
    } catch {}
    try {
      await api('/api/push/subscription', 'DELETE', { endpoint });
      serverOff = true;
    } catch {}
    if (locallyOff || serverOff) {
      enrolled = false;
      if (locallyOff) subscription = null;
      for (const kind of kinds) $(kind).checked = false;
      message(
        locallyOff && !serverOff
          ? 'Alerts are off on this device. The website hasn’t finished turning them off yet.'
          : 'Alerts turned off on this device.',
      );
    } else message('Could not turn off alerts. Please turn them off in your device or browser settings.');
    busy = false;
    availability();
  });
  $('alerts-install').hidden = !installNeeded;
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') registrationPromise.then((own) => own?.update?.()).catch(() => {});
  });
})();
