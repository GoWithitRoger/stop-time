// Shared by the server and classic service worker. This formats app-projected
// forecasts only; it never estimates an arrival or derives one from GPS/traffic.
(() => {
  const kinds = Object.freeze(['morning_scheduled_reminder', 'afternoon_scheduled_reminder']);
  const bases = Object.freeze({
    movement_traffic: 'current bus location and traffic',
    movement_history: 'current bus location and past trips',
    movement: 'current bus location',
    history_traffic_scenario: 'past trips and traffic forecast',
    traffic_scenario: 'traffic forecast and an assumed departure',
    history_scenario: 'past trips and an assumed departure',
    past_trips: 'past trips',
    none: '',
  });
  const exact = (value, keys) =>
    value &&
    typeof value === 'object' &&
    !Array.isArray(value) &&
    Object.keys(value).length === keys.length &&
    keys.every((key) => Object.hasOwn(value, key));
  function validZone(zone) {
    if (typeof zone !== 'string' || !zone || zone.length > 64) return false;
    try {
      new Intl.DateTimeFormat('en-US', { timeZone: zone });
      return true;
    } catch {
      return false;
    }
  }
  function iso(value) {
    if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z$/.test(value)) return false;
    const normalized = value.replace(/(?:\.(\d{1,3}))?Z$/, (_, fraction = '') => `.${fraction.padEnd(3, '0')}Z`);
    return Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === normalized;
  }
  function validEta(eta, observedAt) {
    if (
      !exact(eta, ['state', 'basis', 'updatedAt', 'expiresAt', 'arrival', 'assumedDepartureAt'].concat(Object.hasOwn(eta ?? {}, 'timezone') ? ['timezone'] : [])) ||
      (Object.hasOwn(eta, 'timezone') && !validZone(eta.timezone)) ||
      !Object.hasOwn(bases, eta.basis)
    )
      return false;
    if (eta.state === 'unavailable')
      return (
        eta.basis === 'none' &&
        eta.updatedAt === null &&
        eta.expiresAt === null &&
        eta.arrival === null &&
        eta.assumedDepartureAt === null
      );
    if (
      !['live', 'conditional', 'preliminary'].includes(eta.state) ||
      eta.basis === 'none' ||
      !iso(eta.updatedAt) ||
      !iso(eta.expiresAt)
    )
      return false;
    const observed = Date.parse(observedAt),
      updated = Date.parse(eta.updatedAt),
      expires = Date.parse(eta.expiresAt);
    if (
      !Number.isFinite(observed) ||
      updated < observed - 600000 ||
      updated > observed + 120000 ||
      expires <= observed ||
      expires > updated + 600000 ||
      expires <= updated
    )
      return false;
    const stateBases = {
      live: ['movement_traffic', 'movement_history', 'movement'],
      conditional: ['traffic_scenario', 'history_scenario', 'history_traffic_scenario'],
      preliminary: ['past_trips'],
    };
    if (!stateBases[eta.state].includes(eta.basis)) return false;
    if (
      eta.state === 'conditional'
        ? !iso(eta.assumedDepartureAt)
        : eta.state === 'live'
          ? eta.assumedDepartureAt !== null
          : eta.assumedDepartureAt !== null && !iso(eta.assumedDepartureAt)
    )
      return false;
    const clock = (value) =>
      value === null ||
      (iso(value) && Date.parse(value) <= observed + 21600000 && Date.parse(value) >= observed - 600000);
    if (
      (eta.assumedDepartureAt !== null &&
        (Date.parse(eta.assumedDepartureAt) < observed - 21600000 ||
          Date.parse(eta.assumedDepartureAt) > observed + 21600000)) ||
      !exact(eta.arrival, ['pointAt', 'lowAt', 'highAt', 'target', 'provisional']) ||
      eta.arrival.target !== 'near_stop' ||
      typeof eta.arrival.provisional !== 'boolean'
    )
      return false;
    const a = eta.arrival;
    if (
      ![a.pointAt, a.lowAt, a.highAt].every(clock) ||
      (a.lowAt === null) !== (a.highAt === null) ||
      (a.pointAt === null && a.lowAt === null)
    )
      return false;
    const point = a.pointAt === null ? null : Date.parse(a.pointAt),
      low = a.lowAt === null ? null : Date.parse(a.lowAt),
      high = a.highAt === null ? null : Date.parse(a.highAt);
    return (
      (low === null || point === null || low <= point) &&
      (high === null || point === null || point <= high) &&
      (low === null || high === null || low <= high)
    );
  }
  // Times use the household zone carried in the ETA; without it, the runtime's own zone.
  const clock = (value, zone) =>
    new Intl.DateTimeFormat('en-US', { timeZone: zone, hour: 'numeric', minute: '2-digit' }).format(new Date(value));
  function body(kind, eta, now = Date.now()) {
    const heading = kind === kinds[0] ? 'Morning pickup reminder.' : 'Afternoon pickup reminder.';
    if (eta.state === 'unavailable' || Date.parse(eta.expiresAt) <= now)
      return `${heading} No current ETA is available. Open Bus arrival for the latest update.`;
    const zone = eta.timezone,
      at = (value) => clock(value, zone),
      a = eta.arrival,
      range = a.lowAt && a.highAt ? `${at(a.lowAt)}–${at(a.highAt)}` : null;
    const estimate = a.pointAt
      ? `${at(a.pointAt)}${range && (a.lowAt !== a.pointAt || a.highAt !== a.pointAt) ? ` (${range})` : ''}`
      : range;
    const label = eta.state !== 'live' || a.provisional ? 'Preliminary ETA' : 'ETA';
    const historyOnly = eta.basis === 'past_trips';
    const departureLabel = kind === kinds[0] ? 'Expected to leave preceding stop' : 'Expected school departure';
    const departure = eta.assumedDepartureAt
      ? ` ${departureLabel} at ${at(eta.assumedDepartureAt)} (assumed).`
      : eta.state === 'preliminary' && !historyOnly
        ? ` ${kind === kinds[0] ? 'Preceding-stop departure' : 'School departure'} hasn’t been confirmed yet.`
        : '';
    const limitation = historyOnly ? ' Live bus location and traffic aren’t used.' : '';
    const basis = `Based on ${bases[eta.basis]}.${limitation}`;
    return `${heading} ${label} ${estimate}. ${basis} Updated ${at(eta.updatedAt)}.${departure}`;
  }
  globalThis.BusArrivalReminders = Object.freeze({ kinds, validEta, body });
})();
