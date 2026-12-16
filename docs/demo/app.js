(() => {
  const $ = (id) => document.getElementById(id);
  const text = (id, value) => {
    const el = $(id);
    if (el && el.textContent !== value) el.textContent = value;
  };
  let data = null,
    failed = false,
    loading = false,
    authenticated = false;
  const NORMAL_GPS_AGE_MS = 180000,
    NORMAL_TRAFFIC_AGE_MS = 360000,
    NORMAL_UPDATE_AGE_MS = 300000;
  let sessionGeneration = 0,
    signingOut = false;
  const parsed = (v) => (typeof v === 'string' && Number.isFinite(Date.parse(v)) ? Date.parse(v) : null);
  const canonical = (v) =>
    typeof v === 'string' &&
    /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(v) &&
    (() => {
      const iso = new Date(v).toISOString();
      return v === iso || v === iso.replace(/\.000Z$/, 'Z');
    })();
  // The household zone arrives with the snapshot; without it the device zone applies.
  const validZone = (zone) => {
    if (typeof zone !== 'string') return undefined;
    try {
      new Intl.DateTimeFormat('en-US', { timeZone: zone });
      return zone;
    } catch {
      return undefined;
    }
  };
  function serviceTime(now) {
    try {
      const parts = Object.fromEntries(
        new Intl.DateTimeFormat('en-US', {
          timeZone: validZone(data?.timezone),
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          hourCycle: 'h23',
        })
          .formatToParts(new Date(now))
          .filter((part) => part.type !== 'literal')
          .map((part) => [part.type, part.value]),
      );
      return { date: `${parts.year}-${parts.month}-${parts.day}`, hour: Number(parts.hour) };
    } catch {
      const local = new Date(now + (data?.timezoneOffsetMinutes ?? -360) * 60000);
      return { date: local.toISOString().slice(0, 10), hour: local.getUTCHours() };
    }
  }
  function clock(value, offset = data?.timezoneOffsetMinutes ?? -300) {
    const t = parsed(value);
    if (t === null) return '';
    return new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit', timeZone: 'UTC' }).format(
      new Date(t + offset * 60000),
    );
  }
  function longDate(serviceDate) {
    return new Intl.DateTimeFormat('en-US', {
      weekday: 'long',
      month: 'short',
      day: 'numeric',
      timeZone: 'UTC',
    }).format(new Date(`${serviceDate}T12:00:00Z`));
  }
  function fullTimestamp(value) {
    const t = parsed(value);
    if (t === null) return '';
    const shifted = new Date(t + (data?.timezoneOffsetMinutes ?? -300) * 60000);
    const date = new Intl.DateTimeFormat('en-US', {
      weekday: 'short',
      month: 'short',
      day: 'numeric',
      timeZone: 'UTC',
    }).format(shifted);
    return `${date} at ${clock(value)}`;
  }
  const RECOVERY_WARNING =
    'The bus’s location is updating, but today’s route isn’t confirmed yet, so there’s no arrival estimate.';
  const collectorStates = {
    healthy: '',
    awaiting_response: 'Waiting for the next bus update.',
    credentials_unavailable: 'Live updates are paused right now.',
    collector_failed: 'Live updates are paused right now.',
    collector_stalled: 'Live updates have stopped.',
    not_started: 'Tracking hasn’t started for today yet.',
  };
  function lastSuccessLine(health, recovered, recoveryVehicle, observation) {
    if (recoveryVehicle) return `Bus location updated: ${fullTimestamp(observation.sourceFixAt)}`;
    if (recovered) return `Latest bus update: ${fullTimestamp(health.sourceVerifiedAt)}`;
    if (health.lastSuccessAt) return `Last successful bus update: ${fullTimestamp(health.lastSuccessAt)}`;
    return 'No bus update received yet.';
  }
  function validCollectorHealth(health, generated) {
    if (
      !health ||
      typeof health !== 'object' ||
      Array.isArray(health) ||
      Object.keys(health).sort().join(',') !==
        (Object.hasOwn(health, 'sourceVerifiedAt')
          ? 'checkedAt,lastSuccessAt,sourceVerifiedAt,state'
          : 'checkedAt,lastSuccessAt,state') ||
      !Object.hasOwn(collectorStates, health.state)
    )
      return false;
    if (
      Object.hasOwn(health, 'sourceVerifiedAt') &&
      (!canonical(health.sourceVerifiedAt) || parsed(health.sourceVerifiedAt) > generated + 30000)
    )
      return false;
    for (const value of [health.checkedAt, health.lastSuccessAt])
      if (value !== null && (!canonical(value) || parsed(value) > generated + 30000)) return false;
    if (health.state === 'healthy' && health.lastSuccessAt === null) return false;
    return (
      health.checkedAt === null ||
      health.lastSuccessAt === null ||
      parsed(health.lastSuccessAt) <= parsed(health.checkedAt)
    );
  }
  function range(a, b) {
    const low = clock(a),
      high = clock(b);
    if (!low || !high) return '';
    if (low === high) return low;
    return low.slice(-2) === high.slice(-2) ? `${low.slice(0, -3)}–${high}` : `${low}–${high}`;
  }
  // Relative time to the same issued clock; this never moves or re-estimates the arrival.
  function countdown(value, now, approximate) {
    const t = parsed(value);
    if (t === null || t <= now) return '';
    const minutes = Math.round((t - now) / 60000);
    if (minutes < 1) return 'Due now';
    const span =
      minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} hr${minutes % 60 ? ` ${minutes % 60} min` : ''}`;
    return `In ${approximate ? 'about ' : ''}${span}`;
  }
  function age(value, now, label = 'Updated') {
    const t = parsed(value);
    if (t === null) return 'No update available';
    const seconds = Math.max(0, Math.floor((now - t) / 1000));
    const when =
      seconds < 60
        ? 'less than a minute ago'
        : seconds < 3600
          ? `${Math.floor(seconds / 60)} min ago`
          : `${Math.floor(seconds / 3600)} hr ago`;
    return `${label} ${seconds < 60 ? 'just now' : when}`;
  }
  function direction(now, central) {
    if (data?.serviceDate !== central.date) return 'toSchool';
    if (data?.selectedDirection === 'fromSchool') return 'fromSchool';
    return data?.serviceDate === central.date && central.hour >= 12 ? 'fromSchool' : 'toSchool';
  }
  const weatherLabels = { rain: 'Rain', snow: 'Snow', thunderstorms: 'Thunderstorms', fog: 'Fog', wind: 'Wind' };
  function weatherLine(item, trip, now) {
    if (
      !item ||
      typeof item !== 'object' ||
      Array.isArray(item) ||
      Object.keys(item).sort().join(',') !== 'condition,issuedAt,source,validFrom,validUntil'
    )
      return '';
    const label = weatherLabels[item.condition],
      issued = parsed(item.issuedAt),
      from = parsed(item.validFrom),
      until = parsed(item.validUntil);
    if (
      !label ||
      !['observed', 'forecast'].includes(item.source) ||
      issued === null ||
      from === null ||
      until === null ||
      issued > now + 30000 ||
      now - issued > (item.source === 'observed' ? 90 : 720) * 60000 ||
      from >= until ||
      until <= now
    )
      return '';
    let relevant = from <= now && now < until;
    if (item.source === 'forecast' && ['live', 'conditional', 'preliminary', 'stale'].includes(trip?.state)) {
      const low = parsed(trip?.arrival?.lowAt),
        high = parsed(trip?.arrival?.highAt),
        point = parsed(trip?.arrival?.pointAt);
      if (point !== null && point >= now) relevant = from <= point && point < until;
      else if (high !== null && high >= now) relevant = from <= high && until > Math.max(now, low ?? now);
    }
    if (!relevant) return '';
    return item.source === 'observed' ? `${label} reported nearby` : `${label} forecast around arrival`;
  }
  const bases = {
    movement_traffic: 'Bus location and traffic',
    movement_history: 'Bus location and past trips',
    traffic_scenario: 'Expected departure and traffic forecast',
    history_scenario: 'Expected departure and past trips',
    history_traffic_scenario: 'Past trips and traffic forecast',
    past_trips: 'Past arrival times',
    movement: 'Bus movement',
    none: 'No estimate available yet',
  };
  function movementLocationEligible(trip, state, now) {
    const at = parsed(trip?.afternoonStatus?.updatedAt),
      expiry = parsed(trip?.expiresAt);
    return (
      state === 'live' &&
      trip?.afternoonStatus?.state === 'not_at_school' &&
      ['movement', 'movement_history', 'movement_traffic'].includes(trip?.basis) &&
      trip?.arrival &&
      trip.assumedDepartureAt == null &&
      at !== null &&
      at <= now &&
      now - at <= NORMAL_GPS_AGE_MS &&
      expiry !== null &&
      expiry > now
    );
  }
  function routeProgressAvailable(trip, now) {
    const p = trip?.routeProgress,
      at = parsed(p?.updatedAt);
    return Number.isInteger(p?.bucket) && p.bucket >= 0 && p.bucket <= 4 && at !== null && at <= now;
  }
  function afternoonStatus(trip, now) {
    const observed = trip?.afternoonStatus,
      at = parsed(observed?.updatedAt);
    if (at === null || at > now) return null;
    const old = now - at > NORMAL_GPS_AGE_MS;
    const labels = {
      at_school: old ? 'Last seen at school' : 'Bus at school',
      not_at_school: old ? 'Last seen away from school' : 'Bus not at school',
      departed_school: 'Departed school',
      approaching_dropoff: old ? 'Last seen near bus stop' : 'Approaching bus stop',
      dropoff_departed: 'Departed bus stop',
    };
    if (observed.state === 'not_at_school') {
      if (routeProgressAvailable(trip, now)) labels.not_at_school = 'On the way';
      else labels.not_at_school = '';
    }
    return labels[observed.state]
      ? { label: labels[observed.state], state: observed.state, at: observed.updatedAt, old }
      : null;
  }
  // Morning previous-stop status is a one-off arrival event, so its age says how long the bus has waited,
  // not how old the position is. Position currency comes from the connection, estimate state and source clock.
  function busCaption(morning, status, at, now, moving, lost, sourceAt) {
    const old = at !== null && now - at > NORMAL_GPS_AGE_MS,
      ago = old ? ` ${age(status.updatedAt, now, '').trim()}` : '';
    let previous = 'At previous stop';
    if (morning && at !== null && at <= now) {
      if (lost) {
        const seen = sourceAt !== null && sourceAt <= now && now - sourceAt > NORMAL_GPS_AGE_MS ? ` ${age(new Date(sourceAt).toISOString(), now, '').trim()}` : '';
        previous = `Last seen at previous stop${seen}`;
      } else {
        const minutes = Math.floor((now - at) / 60000);
        if (minutes >= 1)
          previous = `At previous stop for ${minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} hr${minutes % 60 ? ` ${minutes % 60} min` : ''}`}`;
      }
    }
    const labels = morning
      ? { previous_stop_arrived: previous }
      : {
          at_school: old ? `Last seen at school${ago}` : 'At school',
          approaching_dropoff: old ? `Last seen near bus stop${ago}` : 'Almost there',
        };
    return (at !== null && at <= now && labels[status?.state]) || (moving ? 'On the way' : '');
  }
  // Only observed, timed events; the publisher sends the latest status, so earlier steps may be absent.
  function tripEvents(dir, trip, state, now) {
    const events = [],
      add = (label, value) => {
        const t = parsed(value);
        if (t !== null && t <= now) events.push({ t, label, value });
      };
    const arrived = state === 'arrived';
    if (dir === 'fromSchool') {
      const status = trip?.afternoonStatus;
      add(
        'Departed school',
        parsed(trip?.schoolDepartedAt) !== null
          ? trip.schoolDepartedAt
          : status?.state === 'departed_school'
            ? status.updatedAt
            : null,
      );
      if (arrived) add('Arrived at bus stop', trip.updatedAt);
      if (arrived && status?.state === 'dropoff_departed') add('Departed bus stop', status.updatedAt);
    } else {
      const status = trip?.morningStatus,
        kind = status?.state;
      if (kind === 'previous_stop_arrived') add('Arrived at previous stop', status.updatedAt);
      if (kind === 'previous_stop_departed') add('Departed previous stop', status.updatedAt);
      if (arrived) add('Arrived at bus stop', trip.updatedAt);
      if (arrived && kind === 'pickup_departed') add('Departed bus stop', status.updatedAt);
      if (arrived && kind === 'school_arrived') add('Arrived at school', status.updatedAt);
    }
    return events.sort((a, b) => a.t - b.t);
  }
  function showEvents(events) {
    const list = $('trip-events');
    if (!list) return;
    list.hidden = !events.length;
    list.replaceChildren(
      ...events.map((e) => {
        const item = document.createElement('li'),
          name = document.createElement('span'),
          time = document.createElement('span');
        if (e.expected) item.className = 'is-expected';
        name.textContent = e.label;
        time.className = 'event-time';
        time.textContent = clock(e.value);
        item.replaceChildren(name, time);
        return item;
      }),
    );
  }
  function renderProgress(dir, trip, state, now, wrongDay, disconnected) {
    const el = $('trip-progress');
    if (!el) return;
    el.hidden = wrongDay || ['no_service', 'error', 'scheduled'].includes(state);
    const morning = dir === 'toSchool',
      status = morning ? trip?.morningStatus : trip?.afternoonStatus;
    const labels = morning ? ['Previous stop', 'Bus stop', 'School'] : ['School', '', 'Bus stop'];
    let marker = null,
      done = -1,
      next = -1;
    const positions = morning
      ? {
          previous_stop_arrived: [0, -1, -1],
          previous_stop_departed: [0.5, 0, 1],
          pickup_arrived: [1, 0, -1],
          pickup_departed: [1.5, 1, 2],
          school_arrived: [2, 1, -1],
        }
      : {
          at_school: [0, -1, -1],
          departed_school: [1, 0, -1],
          approaching_dropoff: [1, 0, 2],
          dropoff_departed: [2, 2, -1],
        };
    el.dataset.direction = morning ? 'morning' : 'afternoon';
    $('progress-stage-1').hidden = !morning;
    const at = parsed(status?.updatedAt);
    if (at !== null && at <= now && positions[status.state]) [marker, done, next] = positions[status.state];
    else if (state === 'arrived') [marker, done] = morning ? [1, 0] : [2, 1];
    const progress = trip?.routeProgress,
      progressAt = parsed(progress?.updatedAt);
    const coarse =
      !morning &&
      !['arrived', 'no_service', 'error'].includes(state) &&
      status?.state !== 'at_school' &&
      Number.isInteger(progress?.bucket) &&
      progress.bucket >= 0 &&
      progress.bucket <= 4 &&
      progressAt !== null &&
      progressAt <= now;
    if (coarse) {
      marker = [0.2, 0.6, 1, 1.4, 1.8][progress.bucket];
      done = 0;
      next = 2;
    }
    const unknownPosition =
      !morning && marker === null && !wrongDay && !disconnected && movementLocationEligible(trip, state, now);
    // An unmapped position is not an outage and does not belong in the UI.
    // Keep the trip timeline; don't invent a halfway bus marker.
    if (unknownPosition) {
      marker = null;
      done = -1;
      next = -1;
    }
    el.classList.toggle('is-position-unknown', unknownPosition);
    $('progress-bus').setAttribute(
      'aria-label',
      unknownPosition ? 'Bus location known; position on the route isn’t.' : 'Bus position',
    );
    const moving = marker !== null && (morning ? [0.5, 1.5].includes(marker) : marker > 0 && marker < 2);
    const departed = !morning && status?.state === 'dropoff_departed';
    const sourceAt = parsed(trip?.collectorHealth?.sourceVerifiedAt);
    const positionLost =
      disconnected || state === 'stale' || (sourceAt !== null && sourceAt <= now && now - sourceAt > NORMAL_GPS_AGE_MS);
    const caption = departed
      ? 'Departed bus stop'
      : unknownPosition || marker === null || state === 'arrived'
        ? ''
        : busCaption(morning, status, at, now, moving, positionLost, sourceAt);
    text('progress-caption', caption);
    $('progress-caption').hidden = !caption || el.hidden;
    const stale =
      !coarse &&
      (disconnected ||
        state === 'stale' ||
        (at !== null &&
          now - at > NORMAL_GPS_AGE_MS &&
          ['at_school', 'not_at_school', 'approaching_dropoff'].includes(status?.state)) ||
        (morning && status?.state === 'previous_stop_arrived' && positionLost));
    el.classList.remove('is-complete');
    if (departed) el.classList.add('is-complete');
    el.classList.remove('is-last-seen');
    if (stale) el.classList.add('is-last-seen');
    const locationOld = coarse && disconnected;
    if (locationOld) el.classList.add('is-last-seen');
    const freshPosition = [at, coarse ? progressAt : null, sourceAt].some(
      (value) => value !== null && value <= now && now - value <= NORMAL_GPS_AGE_MS,
    );
    el.classList.toggle(
      'is-traveling',
      moving && freshPosition && !el.hidden && !unknownPosition && !disconnected && state !== 'stale',
    );
    el.dataset.marker = marker === null ? 'none' : String(marker);
    $('progress-bus').hidden = marker === null || el.hidden;
    for (let i = 0; i < 3; i++) {
      text(`progress-label-${i}`, labels[i]);
      const node = $(`progress-stage-${i}`);
      for (const c of ['is-passed', 'is-current', 'is-next']) node.classList.remove(c);
      if (i <= done) node.classList.add('is-passed');
      if (i === marker && !unknownPosition) node.classList.add('is-current');
      if (i === next) node.classList.add('is-next');
      node.setAttribute('aria-current', i === marker && !unknownPosition ? 'step' : 'false');
      if (i < 2) {
        const leg = $(`progress-leg-${i}`);
        leg.classList.remove('is-passed');
        leg.classList.remove('is-active');
        if (i < done) leg.classList.add('is-passed');
        if (!unknownPosition && marker !== null && marker > i && marker <= i + 1) leg.classList.add('is-active');
      }
    }
  }
  function showClock(value) {
    const el = $('estimate-time'),
      previous = el.textContent;
    text('estimate-time', value);
    if (previous && previous !== value && /\d/.test(previous) && /\d/.test(value)) {
      el.classList.remove('is-updated');
      void el.offsetWidth;
      el.classList.add('is-updated');
    }
    const parts = value.match(/^(.*) (AM|PM)$/);
    if (parts) {
      const period = document.createElement('span');
      period.className = 'time-period';
      period.textContent = ' ' + parts[2];
      el.replaceChildren(document.createTextNode(parts[1]), period);
    }
  }
  function validNextTrip(next, now, generated) {
    if (
      !next ||
      typeof next !== 'object' ||
      Array.isArray(next) ||
      Object.keys(next).sort().join(',') !== 'direction,scheduledAt,serviceDate,timezoneOffsetMinutes,verifiedAt' ||
      !['toSchool', 'fromSchool'].includes(next.direction)
    )
      return false;
    if (
      !/^\d{4}-\d\d-\d\d$/.test(next.serviceDate) ||
      !Number.isInteger(next.timezoneOffsetMinutes) ||
      next.timezoneOffsetMinutes < -840 ||
      next.timezoneOffsetMinutes > 840 ||
      !canonical(next.scheduledAt) ||
      !canonical(next.verifiedAt)
    )
      return false;
    const scheduled = parsed(next.scheduledAt),
      verified = parsed(next.verifiedAt);
    return (
      generated !== null &&
      verified <= generated &&
      scheduled > now &&
      scheduled <= verified + 7 * 86400000 &&
      verified >= now - 7 * 86400000 &&
      new Date(scheduled + next.timezoneOffsetMinutes * 60000).toISOString().slice(0, 10) === next.serviceDate
    );
  }
  function render() {
    if (!authenticated) return;
    renderView();
    const view = $('arrival-view'),
      shown = view?.dataset?.state;
    document.title = ['live', 'preliminary'].includes(shown)
      ? `${$('estimate-time').textContent} · Bus arrival`
      : shown === 'arrived'
        ? 'Arrived · Bus arrival'
        : 'Bus arrival';
  }
  function renderContact() {
    const line = $('contact-line'),
      contact = data?.contact;
    if (!line) return;
    const valid =
      contact &&
      typeof contact.name === 'string' &&
      typeof contact.email === 'string' &&
      /^[^@\s<>"'?&#%]+@[^@\s<>"'?&#%]+\.[^@\s<>"'?&#%]+$/.test(contact.email);
    if (!valid) {
      line.hidden = true;
      line.replaceChildren();
      return;
    }
    const link = document.createElement('a');
    link.href = `mailto:${contact.email}?subject=Bus%20arrival%20page`;
    link.textContent = contact.email;
    line.replaceChildren(`Question or something looks wrong? Email ${contact.name} at `, link, '.');
    line.hidden = false;
  }
  function renderView() {
    renderContact();
    const now = Date.now(),
      central = serviceTime(now),
      dir = direction(now, central),
      trip = data?.trips?.[dir],
      service = data?.serviceDate;
    text('weather-note', weatherLine(data?.weather?.[dir], trip, now));
    const validDate = typeof service === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(service);
    text(
      'service-date',
      validDate ? longDate(service) : '',
    );
    text('trip-period', dir === 'toSchool' ? 'Morning' : 'Afternoon');
    const generated = parsed(data?.generatedAt),
      expiry = parsed(trip?.expiresAt);
    const wrongDay = validDate && central.date !== service;
    const observation = data?.vehicleObservation;
    const observationAt = parsed(observation?.sourceFixAt),
      observationExpiry = parsed(observation?.expiresAt);
    const recoveryVehicle =
      !wrongDay &&
      data?.selectedDirection === dir &&
      observation?.schemaVersion === 1 &&
      observation?.serviceDate === service &&
      observation?.direction === dir &&
      observation?.mode === 'verified_vehicle_recovery' &&
      observation?.assignmentConfirmed === false &&
      observation?.state === 'fresh' &&
      observation?.reason === 'assignment_unconfirmed' &&
      observationAt !== null &&
      observationExpiry !== null &&
      observationAt <= now &&
      now - observationAt <= NORMAL_GPS_AGE_MS &&
      observationExpiry > now &&
      Number.isFinite(observation?.straightLineMiles) &&
      observation.straightLineMiles >= 0;
    const expired = expiry !== null && expiry <= now;
    const disconnected = generated !== null && now - generated > NORMAL_UPDATE_AGE_MS;
    let state = trip?.state || 'unavailable';
    const pointAt = parsed(trip?.arrival?.pointAt),
      highAt = parsed(trip?.arrival?.highAt);
    const passed = highAt !== null ? highAt <= now : pointAt !== null && pointAt <= now;
    if (wrongDay) state = 'stale';
    else if (generated === null) state = 'unavailable';
    else if (!['arrived', 'no_service'].includes(state) && (disconnected || expired || passed)) state = 'stale';
    const healthRecord =
      trip && Object.hasOwn(trip, 'collectorHealth')
        ? trip.collectorHealth
        : data?.selectedDirection === dir
          ? data?.collectorHealth
          : null;
    const healthValid = generated !== null && validCollectorHealth(healthRecord, generated);
    const collectorDegraded =
      healthValid &&
      !['healthy', 'not_started'].includes(healthRecord.state) &&
      !['arrived', 'no_service'].includes(trip?.state);
    const notice = $('collector-notice');
    if (notice) {
      const showCollector = collectorDegraded && !wrongDay;
      notice.hidden = !showCollector;
      const health = showCollector ? healthRecord : null;
      const recovered =
        health &&
        ['collector_failed', 'credentials_unavailable'].includes(health.state) &&
        canonical(health.checkedAt) &&
        canonical(health.sourceVerifiedAt) &&
        parsed(health.sourceVerifiedAt) > parsed(health.checkedAt);
      const warning = recoveryVehicle
        ? RECOVERY_WARNING
        : recovered
          ? 'Live updates are back, but today’s estimate isn’t ready yet.'
          : health?.state === 'collector_failed'
            ? 'Today’s trip isn’t confirmed yet. Still checking.'
            : health
              ? collectorStates[health.state]
              : '';
      text('collector-warning', warning);
      text('last-success', health ? lastSuccessLine(health, recovered, recoveryVehicle, observation) : '');
    }
    const el = $('estimate-time');
    el.classList.remove('is-range');
    el.classList.remove('is-message');
    text('estimate-range', '');
    text('estimate-countdown', '');
    text('estimate-message', '');
    text('next-trip-note', '');
    // A failed page refresh keeps the original clocks, which keep aging; say why nothing changes.
    text('connection-error', failed ? 'Can’t reach the bus page right now. Retrying automatically.' : '');
    text('estimate-heading', 'Estimated arrival at bus stop');
    $('status-label').hidden = false;
    $('evidence-caption').hidden = false;
    const confirmedSchoolDeparture =
      !wrongDay &&
      dir === 'fromSchool' &&
      parsed(trip?.schoolDepartedAt) !== null &&
      parsed(trip.schoolDepartedAt) <= now;
    const trafficAt = parsed(trip?.trafficCheckedAt);
    const severity = { light: 'Light traffic', moderate: 'Moderate traffic', heavy: 'Heavy traffic' }[
      trip?.trafficSummary?.level
    ];
    const expected = trip?.trafficSummary?.timing === 'expected';
    const oldTraffic = trafficAt !== null && now - trafficAt > NORMAL_TRAFFIC_AGE_MS;
    let trafficText = '';
    if (!wrongDay && trip?.arrival && severity && trafficAt !== null) {
      trafficText = `${oldTraffic ? 'Last check: ' : ''}${severity}${expected ? ' expected' : ''}`;
      if (oldTraffic) trafficText += ` · ${clock(trip.trafficCheckedAt)}`;
    }
    text('traffic-note', trafficText);
    const trafficAge =
      trafficAt !== null && now - trafficAt > NORMAL_TRAFFIC_AGE_MS
        ? ` · ${age(trip.trafficCheckedAt, now, 'Traffic checked')}`
        : '';
    text('basis-line', bases.none);
    text('freshness', wrongDay ? '' : age(trip?.updatedAt, now) + trafficAge);
    if (wrongDay) text('weather-note', '');
    // The standing arrival-boundary caveat lives in Help; this line is for state-specific limits.
    text('limitation', '');
    const forecast = !wrongDay && ['live', 'conditional', 'preliminary', 'stale'].includes(state) && trip?.arrival;
    const busStatus = !wrongDay && dir === 'fromSchool' ? afternoonStatus(trip, now) : null;
    renderProgress(dir, trip, state, now, wrongDay, disconnected || collectorDegraded);
    showEvents(wrongDay ? [] : tripEvents(dir, trip, state, now));
    const scheduleTime = parsed(trip?.scheduledAt);
    const serviceStart = validDate
      ? Date.parse(`${service}T00:00:00Z`) - (data?.timezoneOffsetMinutes ?? 0) * 60000
      : null;
    const validSchedule =
      !wrongDay &&
      trip?.state === 'scheduled' &&
      trip.arrival === null &&
      trip.assumedDepartureAt === null &&
      trip.basis === 'none' &&
      canonical(trip.scheduledAt) &&
      scheduleTime >= serviceStart &&
      scheduleTime < serviceStart + 86400000;
    const upcoming = data?.nextTrip;
    const currentEstimate = forecast && !passed;
    const useUpcoming =
      validNextTrip(upcoming, now, generated) &&
      !recoveryVehicle &&
      !currentEstimate &&
      (upcoming.serviceDate !== service || (!trip?.arrival && !['arrived', 'no_service'].includes(trip?.state)));
    if (useUpcoming) {
      const nextDay = upcoming.serviceDate !== service;
      text('service-date', longDate(upcoming.serviceDate));
      text('trip-period', upcoming.direction === 'toSchool' ? 'Morning' : 'Afternoon');
      $('trip-progress').hidden = true;
      $('progress-bus').hidden = true;
      $('evidence-caption').hidden = true;
      showEvents([]);
      if (nextDay && notice) notice.hidden = true;
      $('arrival-view').dataset.state = 'scheduled';
      $('status-label').hidden = false;
      text('estimate-heading', nextDay ? 'Next scheduled pickup' : 'Scheduled pickup');
      text('status-label', 'Schedule only');
      showClock(clock(upcoming.scheduledAt, upcoming.timezoneOffsetMinutes));
      text('estimate-message', 'Scheduled pickup. A live arrival estimate is not available yet.');
      text('basis-line', '');
      text('freshness', `Schedule verified: ${fullTimestamp(upcoming.verifiedAt)}`);
      text('limitation', 'A scheduled time does not confirm departure or arrival.');
      text('weather-note', '');
      text('traffic-note', '');
      return;
    }
    if (validSchedule && !recoveryVehicle) {
      $('trip-progress').hidden = true;
      $('progress-bus').hidden = true;
      showEvents([]);
      $('arrival-view').dataset.state = 'scheduled';
      text('estimate-heading', 'Scheduled stop time');
      text('estimate-time', clock(trip.scheduledAt) || 'Time unavailable');
      text('status-label', 'Schedule only');
      text('estimate-message', 'Schedule only. Live tracking is unavailable; arrival is unconfirmed.');
      text('limitation', 'A scheduled time does not confirm that the bus has arrived.');
      text('basis-line', '');
      text('freshness', '');
      $('evidence-caption').hidden = true;
      $('status-label').hidden = false;
      if (!clock(trip.scheduledAt)) el.classList.add('is-message');
      return;
    }
    if (forecast && (!recoveryVehicle || (state === 'live' && !collectorDegraded))) {
      const a = trip.arrival,
        window = range(a.lowAt, a.highAt),
        point = clock(a.pointAt),
        retained = state === 'stale' || collectorDegraded,
        preliminary =
          ['conditional', 'preliminary'].includes(state) ||
          trip.basis === 'past_trips' ||
          trip.assumedDepartureAt !== null;
      text('status-label', retained ? 'Last estimate' : preliminary ? 'Preliminary estimate' : 'Estimated arrival');
      $('status-label').hidden = !retained && !preliminary;
      const previous =
        dir === 'toSchool' && ['previous_stop_arrived', 'previous_stop_departed'].includes(trip?.morningStatus?.state)
          ? trip.morningStatus
          : null;
      // While the bus waits at the previous stop the point is the earliest plausible arrival.
      const waitingEarliest =
        !retained &&
        !preliminary &&
        previous?.state === 'previous_stop_arrived' &&
        ['movement', 'movement_history', 'movement_traffic'].includes(trip.basis) &&
        parsed(previous.updatedAt) !== null &&
        parsed(previous.updatedAt) <= now;
      if (waitingEarliest) text('estimate-heading', 'Earliest arrival at bus stop');
      $('arrival-view').dataset.state = retained ? 'stale' : preliminary ? 'preliminary' : 'live';
      showClock(point || window || 'Estimate unavailable');
      if (!point && window) el.classList.add('is-range');
      if (!retained && !passed && !waitingEarliest) text('estimate-countdown', countdown(a.pointAt, now, preliminary));
      if (point && window) {
        // The big clock already shows AM/PM; repeat it only when the window crosses noon or midnight.
        const period = point.slice(-3),
          shortWindow = window.endsWith(period) && !window.slice(0, -3).includes(' ') ? window.slice(0, -3) : window;
        const label = document.createElement('span'),
          value = document.createElement('span');
        label.className = 'range-label';
        label.textContent = 'Range ';
        value.className = 'range-value';
        value.textContent = shortWindow;
        $('estimate-range').replaceChildren(label, value);
      }
      text('basis-line', bases[trip.basis] || bases.none);
      const historyOnly = trip.basis === 'past_trips';
      const departureObserved =
        confirmedSchoolDeparture ||
        busStatus?.state === 'departed_school' ||
        previous?.state === 'previous_stop_departed';
      // An assumed departure is listed as a not-yet-observed step, after the observed ones.
      if (trip.assumedDepartureAt && !departureObserved)
        showEvents([
          ...tripEvents(dir, trip, state, now),
          {
            t: parsed(trip.assumedDepartureAt),
            label: dir === 'toSchool' ? 'Expected to leave previous stop' : 'Expected to leave school',
            value: trip.assumedDepartureAt,
            expected: true,
          },
        ]);
      const notes = waitingEarliest ? ['Waiting at the previous stop. Arrival depends on when it leaves.'] : [];
      if (passed || trip.notice === 'arrival_unknown') notes.push('Arrival hasn’t been confirmed.');
      else if (disconnected || trip.notice === 'updates_paused') notes.push('Updates paused.');
      if (historyOnly) notes.push('Live bus location and traffic aren’t used.');
      else if (preliminary && !trip.assumedDepartureAt) notes.push('Departure hasn’t been confirmed yet.');
      text('estimate-message', notes.join(' '));
      return;
    }
    $('arrival-view').dataset.state = state;
    if (state === 'arrived') {
      const morningStatus =
        dir === 'toSchool' && trip?.morningStatus && typeof trip.morningStatus === 'object'
          ? trip.morningStatus.state
          : null;
      const morningLabels = {
        pickup_arrived: 'Arrived at bus stop',
        pickup_departed: 'Arrived at bus stop',
        school_arrived: 'Arrived at school',
      };
      const isMorning = dir === 'toSchool';
      const schoolArrived = isMorning && morningStatus === 'school_arrived';
      const actual = clock(schoolArrived ? trip?.morningStatus?.updatedAt : trip?.updatedAt);
      const eventLabel = isMorning ? morningLabels[morningStatus] || 'Arrived at bus stop' : 'Arrived at bus stop';
      text('estimate-heading', eventLabel);
      text('status-label', eventLabel);
      $('status-label').hidden = true;
      showClock(actual || 'Time unavailable');
      if (!actual) el.classList.add('is-message');
      // The event list carries the stop times.
      $('evidence-caption').hidden = true;
      text('basis-line', '');
      text('freshness', '');
      text(
        'next-trip-note',
        isMorning
          ? 'This page switches to the afternoon trip at noon.'
          : 'This page switches to the next day at midnight.',
      );
      text('limitation', '');
      return;
    }
    if (recoveryVehicle && state !== 'no_service') {
      $('arrival-view').dataset.state = 'vehicle-recovery';
      text('estimate-heading', 'Bus location');
      text('status-label', 'Bus location');
      showClock(`${observation.straightLineMiles.toFixed(2)} miles from the stop`);
      el.classList.add('is-message');
      text('estimate-range', '');
      text('basis-line', 'Straight-line distance · not an ETA');
      const fixClock = clock(observation.sourceFixAt);
      text('freshness', `${fixClock} · ${age(observation.sourceFixAt, now, 'Location updated')}`);
      text('estimate-message', 'Today’s route isn’t confirmed yet.');
      text('traffic-note', '');
      text('next-trip-note', '');
      text('weather-note', '');
      text('limitation', '');
      $('evidence-caption').hidden = false;
      showEvents([]);
      $('trip-progress').hidden = true;
      $('progress-bus').hidden = true;
      return;
    }
    el.classList.add('is-message');
    const states = {
      waiting: [
        'Next trip',
        'Waiting for an estimate',
        'An estimate appears here once the bus is tracked for this trip. This page refreshes itself.',
      ],
      unavailable: [
        'Next trip',
        'Estimate unavailable',
        'There is not enough current information to show an estimate.',
      ],
      stale: ['Updates paused', 'Estimate unavailable', 'Waiting for an estimate for this trip.'],
      error: ['Reconnecting', 'Estimate unavailable', 'Couldn’t refresh the estimate. Retrying automatically.'],
      no_service: ['Service status', 'No service today', 'No trip is expected today.'],
      delayed: [
        'Trip status',
        'Arrival not confirmed',
        'The previous arrival window has passed without a confirmed arrival.',
      ],
    };
    const [label, title, message] = states[state] || states.unavailable;
    text('status-label', label);
    text('estimate-time', title);
    text('estimate-message', message);
    // The headline already says there is no estimate; the bus state shows on the timeline.
    if (['waiting', 'unavailable'].includes(state) || !states[state]) $('status-label').hidden = true;
    if (state === 'error') text('connection-error', '');
    if (state === 'no_service') {
      text('limitation', '');
      $('evidence-caption').hidden = true;
    }
    if (state === 'stale' || state === 'error') text('basis-line', 'No current estimate');
  }
  function showLogin() {
    sessionGeneration += 1;
    authenticated = false;
    data = null;
    failed = false;
    document.title = 'Bus arrival';
    $('login-view').hidden = false;
    $('arrival-view').hidden = true;
    const error = new URLSearchParams(location.search).get('error');
    if (error)
      text(
        'login-error',
        error === 'attempts' ? 'Too many attempts. Try again in 10 minutes.' : 'That code was not accepted.',
      );
  }
  async function refresh() {
    if (loading || signingOut) return;
    loading = true;
    const generation = sessionGeneration;
    try {
      const response = await fetch('/api/status', {
        cache: 'no-store',
        credentials: 'same-origin',
        signal: AbortSignal.timeout(10000),
      });
      if (generation !== sessionGeneration) return;
      if (response.status === 401) {
        showLogin();
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      const latest = await response.json();
      // Fetch and body decoding can both finish after signout/session expiry.
      if (generation !== sessionGeneration) return;
      data = latest;
      failed = false;
      authenticated = true;
      $('login-view').hidden = true;
      $('arrival-view').hidden = false;
      render();
    } catch {
      if (generation !== sessionGeneration) return;
      failed = true;
      if (authenticated) render();
      else {
        showLogin();
        text('login-error', 'The website is temporarily unavailable. Please try again.');
      }
    } finally {
      loading = false;
    }
  }
  $('signout').addEventListener('click', async () => {
    if (signingOut) return;
    signingOut = true;
    sessionGeneration += 1;
    try {
      const r = await fetch('/api/session', {
        method: 'DELETE',
        credentials: 'same-origin',
        signal: AbortSignal.timeout(10000),
      });
      if (!r.ok) throw new Error('failed');
      showLogin();
    } catch {
      text('connection-error', 'Could not sign out. Please try again.');
    } finally {
      signingOut = false;
    }
  });
  document.addEventListener('arrival-session-expired', showLogin);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
  setInterval(() => {
    if (!document.hidden) refresh();
  }, 30000);
  setInterval(render, 15000);
  refresh();
})();
