"""Causal, exact-scope historical forecasts before departure (no provider I/O)."""
from __future__ import annotations
import datetime as dt
import statistics
import math
from stoptime.telemetry import MAX_FRESH_FIX_AGE_SECONDS, parse_server_time
from dataclasses import replace
from stoptime.history import CandidateEvaluation, EstimateProvenance, _target_identity
from stoptime.route_learning import _haversine_miles

UTC=dt.timezone.utc
PRECEDING_DEPARTURE_RADIUS_MILES=0.04


def _minute(value, zone):
    local=value.astimezone(zone)
    return local.hour*60+local.minute+local.second/60


def _arrival_clock_point(rows, day):
    """A gradual weekday/recency blend, retaining every comparable prior day.

    Recent days have a four-week half-life. Matching weekdays get a bounded
    extra weight that grows with their observed support, rather than switching
    to an exclusive weekday cohort when a fifth matching day arrives.
    """
    weekday_days=sum(source_day.weekday()==day.weekday() for source_day in rows)
    weekday_bonus=weekday_days/(weekday_days+3)
    weighted=[]
    for source_day,row in sorted(rows.items()):
        weight=2**(-(day-source_day).days/28)
        if source_day.weekday()==day.weekday():weight*=1+weekday_bonus
        weighted.append((row[0],weight))
    return math.fsum(minute*weight for minute,weight in weighted)/math.fsum(weight for _,weight in weighted)


def _observed_preceding_departure(points, origin, arrival):
    """Midpoint of the last close fix and first exit, never first-log time."""
    if origin is None or len(origin)!=2 or None in origin:return None
    inside=[p for p in points if p.fix_at<arrival and _haversine_miles(*origin,p.latitude,p.longitude)<=PRECEDING_DEPARTURE_RADIUS_MILES]
    if len(inside)<2:return None
    last=inside[-1]
    outside=next((p for p in points if p.fix_at>last.fix_at
        and _haversine_miles(*origin,p.latitude,p.longitude)>PRECEDING_DEPARTURE_RADIUS_MILES),None)
    if outside is None or not 0<(outside.fix_at-last.fix_at).total_seconds()<=120:return None
    departure=last.fix_at+(outside.fix_at-last.fix_at)/2
    return departure if 0<(arrival-departure).total_seconds()<=7200 else None


def _preceding_departure_rows(sample, learner, origin):
    """(departure minute, arrival minute) per strictly earlier day, exact scope."""
    day=dt.date.fromisoformat(str(sample['serviceDate']));prior=learner.before(day)
    target=_target_identity(sample.get('targetLatitude'),sample.get('targetLongitude'),sample.get('targetStopTime'))
    if sample.get('_targetIdentity') and target!=sample['_targetIdentity']:return None
    scope=(str(sample.get('route_label') or ''),'toschool',str(sample.get('run_label') or ''),str(target))
    rows={}
    for key,raw in prior.journeys.items():
        if len(key)<5 or tuple(key[1:5])!=scope:continue
        source_day=dt.date.fromisoformat(key[0])
        if not 0<(day-source_day).days<=prior.history_horizon_days:continue
        points=prior._distinct_journey_points(raw)
        if not points:continue
        arrivals=[p.fix_at+dt.timedelta(minutes=p.remaining_minutes) for p in points]
        if (max(arrivals)-min(arrivals)).total_seconds()>1 or arrivals[0].astimezone(prior.local_timezone).date()!=source_day:continue
        departure=_observed_preceding_departure(points,origin,arrivals[0])
        if departure is not None:
            rows[source_day]=(_minute(departure,prior.local_timezone),_minute(arrivals[0],prior.local_timezone))
    return rows


def historical_preceding_departure_evidence(sample, learner, origin):
    """Exact morning origin departures on completed, strictly earlier days."""
    try:
        rows=_preceding_departure_rows(sample,learner,origin)
        if not rows:return None
        minutes=[row[0] for row in rows.values()]
        return {'medianDepartureMinute':statistics.median(minutes),'supportingJourneys':len(rows)}
    except (AttributeError,KeyError,TypeError,ValueError):return None


WAITING_WIDEN_METHODS={'route_traffic_current','route_history_current'}


def widen_for_preceding_stop_wait(sample, learner, evaluation, *, origin, now):
    """Widen only the high edge while the bus still waits at the preceding stop.

    The point is then the earliest plausible arrival ("latest fix + drive");
    the high edge covers a departure at the 90th percentile of the prior days'
    departure clocks later than the fix, plus the 90th percentile drive.
    Returns None whenever the rule does not apply.
    """
    from stoptime.route_matching import weighted_quantile
    try:
        if (evaluation is None or learner is None or origin is None or len(origin)!=2 or None in origin
            or evaluation.status not in {'point_forecast','bounds_only'}
            or evaluation.method not in WAITING_WIDEN_METHODS
            or evaluation.high_at is None or not _aware(evaluation.fix_at)
            or evaluation.provenance is None
            or ''.join(c for c in str(sample.get('tripType','')).lower() if c.isalnum())!='toschool'
            or str(sample.get('telemetryState','')).casefold()!='fresh'
            or str(sample.get('identityEvidenceState','')).casefold()!='matched'
            or not 0<=(now-evaluation.fix_at).total_seconds()<=MAX_FRESH_FIX_AGE_SECONDS):
            return None
        lat,lon=sample.get('busLatitude'),sample.get('busLongitude')
        if lat is None or lon is None or _haversine_miles(*origin,lat,lon)>PRECEDING_DEPARTURE_RADIUS_MILES:
            return None
        rows=_preceding_departure_rows(sample,learner,origin)
        if not rows or len(rows)<3:return None
        zone=learner.before(dt.date.fromisoformat(str(sample['serviceDate']))).local_timezone
        fix_minute=_minute(evaluation.fix_at,zone)
        later=[dep for dep,_ in rows.values() if dep>fix_minute]
        quantile=lambda values:weighted_quantile(values,[1.0]*len(values),.9)
        if later:
            day=evaluation.fix_at.astimezone(zone).date()
            start=dt.datetime.combine(day,dt.time(),tzinfo=zone)
            departure_high=(start+dt.timedelta(minutes=quantile(later))).astimezone(UTC)
            fallback='none'
        else:
            departure_high=evaluation.fix_at+dt.timedelta(minutes=3)
            fallback='fix_plus_3_minutes'
        drive_high=quantile([arrival-departure for departure,arrival in rows.values()])
        base_high=evaluation.high_at
        new_high=max(base_high,departure_high+dt.timedelta(minutes=drive_high))
        wait={'rule':'later_departure_p90_plus_drive_p90_v1','departureJourneys':len(rows),
            'laterDepartureJourneys':len(later),'departureHighAt':departure_high.isoformat(),
            'driveHighMinutes':float(drive_high),'baseHighAt':base_high.isoformat(),'fallback':fallback}
        provenance=replace(evaluation.provenance,estimate={**evaluation.provenance.estimate,'precedingStopWait':wait})
        changes={'high_at':new_high,'provenance':provenance}
        if evaluation.high_minutes is not None and evaluation.evidence_at is not None:
            changes['high_minutes']=max(evaluation.high_minutes,(new_high-evaluation.evidence_at).total_seconds()/60)
        return replace(evaluation,**changes)
    except (AttributeError,KeyError,TypeError,ValueError):return None


def historical_predeparture(sample, learner, *, now, traffic_evidence=None,max_traffic_age_seconds=180,
                            planning_origin=None, planning_departure_at=None, base=None):
    """Use completed earlier service days once each; never infer a live position.

    To-school forecasts use observed Family Stop arrival clocks without
    inventing a departure from the later School Anchor. Their point gradually
    blends weekday and recent-day evidence. Bounds retain the complete observed
    range plus two minutes, not a claimed probability or calibration.
    From-school departure must be observed, not inferred from first-log time.

    ``base`` is the caller's earlier ``EstimateProvenance`` for this sample; its
    traffic mapping is the starting point for the returned traffic provenance.
    The sample is never mutated.
    """
    if learner is None or now.tzinfo is None or sample.get('_normalServiceDay') is False:
        return None
    if sample.get('arrivalConfirmed') or any(sample.get(k) for k in ('assignmentChanged','targetChanged','quarantined')):
        return None
    if str(sample.get('identityEvidenceState','')).lower() in {'mismatch','mismatched','invalid','quarantined'}:
        return None
    try:
        day=dt.date.fromisoformat(str(sample['serviceDate']))
        prior=learner.before(day)
        zone=prior.local_timezone
    except (KeyError,TypeError,ValueError,AttributeError):
        return None
    if day != now.astimezone(zone).date():
        return None
    direction=''.join(c for c in str(sample.get('tripType','')).lower() if c.isalnum())
    derived_target=_target_identity(sample.get('targetLatitude'),sample.get('targetLongitude'),sample.get('targetStopTime'))
    target=sample.get('_targetIdentity') or derived_target
    if sample.get('_targetIdentity') and derived_target and target!=derived_target:
        return None
    scope=(str(sample.get('route_label') or ''),direction,str(sample.get('run_label') or ''),str(target))
    if not all(scope) or direction not in {'toschool','fromschool'}:
        return None
    rows={}
    road_pairs={}
    conflicting_days=set()
    origin=(sample.get('originLatitude'),sample.get('originLongitude'))
    for key, raw in prior.journeys.items():
        if len(key)<5 or tuple(key[1:5])!=scope:
            continue
        points=prior._distinct_journey_points(raw)
        if not points:
            continue
        arrivals=[p.fix_at+dt.timedelta(minutes=p.remaining_minutes) for p in points]
        # Every point's remaining time is tied to the same reconstructed outcome.
        if (max(arrivals)-min(arrivals)).total_seconds()>1:
            continue
        arrival=arrivals[0]
        try:source_day=dt.date.fromisoformat(key[0])
        except (TypeError,ValueError):continue
        if arrival.astimezone(zone).date()!=source_day:continue
        if not 0<(day-source_day).days<=prior.history_horizon_days:
            continue
        departure=None
        if direction=='fromschool':
            if None in origin:
                continue
            if any(v is None for v in (points[0].origin_latitude,points[0].origin_longitude)):
                continue
            if _haversine_miles(*origin,points[0].origin_latitude,points[0].origin_longitude)>.02:
                continue
            inside=[p for p in points if _haversine_miles(*origin,p.latitude,p.longitude)<=.12]
            if len(inside)<2:
                continue
            last=inside[-1]
            outside=next((p for p in points if p.fix_at>last.fix_at and _haversine_miles(*origin,p.latitude,p.longitude)>.12),None)
            if outside is None or not 0<(outside.fix_at-last.fix_at).total_seconds()<=120:
                continue
            departure=last.fix_at+(outside.fix_at-last.fix_at)/2
            if not 0<(arrival-departure).total_seconds()<=7200:
                continue
        if direction=='toschool':departure=_observed_preceding_departure(points,planning_origin,arrival)
        row=(_minute(arrival,zone),_minute(departure,zone) if departure else None,arrival)
        if source_day in rows and rows[source_day]!=row:conflicting_days.add(source_day)
        rows[source_day]=row
        if departure is not None:
            road_origin=planning_origin if direction=='toschool' else origin
            # One nearest-to-departure road estimate per day. The difference
            # retains usual bus stops, indirect routing and driving behavior.
            matched=[]
            for p in points:
                fetched=getattr(p,'traffic_fetched_at',None)
                source_fix=getattr(p,'traffic_source_fix_at',None)
                request_departure=getattr(p,'traffic_request_departure_at',None)
                road=getattr(p,'traffic_duration_seconds',None)
                lat=getattr(p,'traffic_source_latitude',None)
                lon=getattr(p,'traffic_source_longitude',None)
                road=_positive_number(road)
                if (not _aware(fetched) or not _aware(request_departure)
                    or road is None or lat is None or lon is None):continue
                if getattr(p,'traffic_provider',None)!='google_routes':continue
                method=getattr(p,'traffic_method',None)
                # Fixed-origin road hypotheses have no source GPS. They are
                # predeparture-only pairs, observed close to actual departure.
                if method=='traffic_aware_fixed_origin':
                    if source_fix is not None:continue
                    if not -300<=(fetched-departure).total_seconds()<=180:continue
                    if fetched>arrival:continue
                elif method=='traffic_aware':
                    if not _aware(source_fix):continue
                    if not 0<=(fetched-source_fix).total_seconds()<=180:continue
                else:
                    continue  # Ordered/leg requests cannot replace direct pairs.
                if getattr(p,'traffic_destination_identity',None)!=target:continue
                if abs((request_departure-departure).total_seconds())>300:continue
                if _haversine_miles(*road_origin,lat,lon)>(.04 if direction=='toschool' else .12):continue
                overhead=(arrival-departure).total_seconds()-road
                if not -road<=overhead<=7200:continue
                matched.append((abs((request_departure-departure).total_seconds()),
                                abs((fetched-departure).total_seconds()),fetched,road))
            if matched:road_pairs[source_day]=min(matched,key=lambda r:(r[0],r[1],r[2]))[3]

    for source_day in conflicting_days:
        rows.pop(source_day,None);road_pairs.pop(source_day,None)
    if not rows:
        return None
    # Every comparable prior day stays in the cohort for both directions. A
    # walk-forward check over 32 afternoons (Oct 2026) found an exclusive
    # same-weekday cohort less accurate than the recency/weekday blend.
    weekday={d:r for d,r in rows.items() if d.weekday()==day.weekday()}  # reported only
    cohort=rows
    selected=list(cohort.values())
    sparse_buffer=4 if len(selected)==1 else 3 if len(selected)==2 else 2
    arrivals=[r[0] for r in selected]
    # Avoid treating a mixture of radically different timetable regimes as one.
    if max(arrivals)-min(arrivals)>90:
        return None
    departures=[r[1] for r in selected if r[1] is not None]
    start=dt.datetime.combine(day,dt.time(),tzinfo=zone)
    at=lambda minute:(start+dt.timedelta(minutes=minute)).astimezone(UTC)
    assumed=at(statistics.median(departures)) if direction=='fromschool' and departures else None
    # To-school arrival history has no observed origin departure. Keep its
    # planning window until the arrival interval ends; do not repurpose school
    # coordinates or the first logged fix as a departure hypothesis.
    valid_until=at(max(departures)+5) if direction=='fromschool' and departures else at(max(arrivals)+sparse_buffer)
    if direction=='fromschool' and (not departures or now>=valid_until):return None
    # A fresh observed bus past the origin needs the movement model instead.
    if direction=='fromschool' and sample.get('telemetryState')=='fresh' and sample.get('identityEvidenceState')=='matched':
        lat,lon=sample.get('busLatitude'),sample.get('busLongitude')
        if lat is not None and lon is not None and _haversine_miles(*origin,lat,lon)>.2:
            return None
    point=at(_arrival_clock_point(cohort,day))
    low,high=at(min(arrivals)-sparse_buffer),at(max(arrivals)+sparse_buffer)
    evidence_at=max(r[2] for r in selected)
    historical_point,historical_low,historical_high,historical_evidence=point,low,high,evidence_at
    traffic_used=False
    paired_days=[d for d in cohort if d in road_pairs]
    road=None
    traffic_reason='historical_baseline_selected'
    normal_road=None;road_delta=None;normal_mapping=None;used_paired_days=[]
    from stoptime.route_traffic import traffic_relevance_weight
    traffic_weight=traffic_relevance_weight(traffic_evidence,now,max_traffic_age_seconds)
    if traffic_evidence is not None:
        fresh=_fresh_traffic(traffic_evidence,now,max_traffic_age_seconds)
        coordinates=getattr(traffic_evidence,'waypoint_coordinates',())
        if (direction=='fromschool' and fresh and traffic_evidence.origin_kind=='fixed_stop'
            and len(traffic_evidence.waypoint_ids)==2
            and len(coordinates)==2 and None not in origin
            and _haversine_miles(*origin,*coordinates[0])<=.12
            and _destination_matches(sample,coordinates[-1])
            and getattr(traffic_evidence,'provider_departure_at',None) is not None):
            road=_positive_number(traffic_evidence.duration_seconds)
        if road is not None and paired_days:
            # Retain every day in the selected timetable cohort. Current road
            # conditions adjust only days with comparable direct-road evidence.
            shifted_rows={d:(max(row[1],row[0]+(road-road_pairs[d])*traffic_weight/60)
                      if d in road_pairs else row[0],)+tuple(row[1:]) for d,row in cohort.items()}
            adjusted=[r[0] for r in shifted_rows.values()]
            point=at(_arrival_clock_point(shifted_rows,day))
            low=min(low,at(min(adjusted)-2))
            high=max(high,at(max(adjusted)+2))
            evidence_at=traffic_evidence.fetched_at
            traffic_used=True
            traffic_reason='history_with_current_road_traffic'
            used_paired_days=paired_days
    if direction=='toschool' and traffic_evidence is not None:
        coordinates=getattr(traffic_evidence,'waypoint_coordinates',())
        hypothesis=getattr(traffic_evidence,'departure_hypothesis_at',None)
        provider_departure=getattr(traffic_evidence,'provider_departure_at',None)
        # This origin is an exact selected preceding stop, never the later
        # school-end stop. Keep the provider's original future clock.
        compatible=(planning_origin is not None and len(planning_origin)==2
            and None not in planning_origin and len(coordinates)>=2
            and traffic_evidence.origin_kind=='fixed_stop'
            and _fresh_traffic(traffic_evidence,now,max_traffic_age_seconds)
            and _aware(planning_departure_at) and planning_departure_at>now
            and hypothesis==planning_departure_at and provider_departure==hypothesis
            and _haversine_miles(*planning_origin,*coordinates[0])<=.02
            and _destination_matches(sample,coordinates[-1]))
        current_mapping=_traffic_geofence_mapping(traffic_evidence) if compatible else None
        road=_positive_number(getattr(traffic_evidence,'duration_seconds',None)) if compatible else None
        if compatible and road is not None and paired_days and len(coordinates)==2 and current_mapping is not None:
            # Prefer empirical road comparators from the same preceding origin
            # and target, close to observed departure. Unpaired bus arrival days
            # keep their full weight and therefore limit sparse road influence.
            fraction=current_mapping.leg_distance_fraction
            adjusted={d:(row[0]+(road-road_pairs[d])*fraction*traffic_weight/60,row[1],row[2])
                      if d in road_pairs else row for d,row in cohort.items()}
            previous_point=point
            point=at(_arrival_clock_point(adjusted,day))
            shifted=[r[0] for r in adjusted.values()]
            low=min(low,at(min(shifted)-2));high=max(high,at(max(shifted)+2))
            road_delta=(point-previous_point).total_seconds()
            normal_road=statistics.median(road_pairs[d] for d in paired_days)*fraction
            normal_mapping=current_mapping;used_paired_days=paired_days
            evidence_at=traffic_evidence.fetched_at;traffic_used=True;assumed=planning_departure_at
            traffic_reason='history_with_matched_forecast_road_traffic'
        else:
            traffic_reason='normal_road_reference_unavailable' if compatible else 'forecast_road_scope_incompatible'
    if direction=='toschool' and traffic_used:
        if point<=planning_departure_at:
            # Reject a borrowed road anomaly that would imply arrival before
            # its supported hypothetical predecessor departure. Keep the bus
            # baseline, rather than inventing a floor or an overhead correction.
            point,low,high,evidence_at=historical_point,historical_low,historical_high,historical_evidence
            traffic_used=False;road_delta=normal_road=normal_mapping=None;assumed=None;used_paired_days=[]
            traffic_reason='forecast_road_anomaly_physically_incompatible'
        else:
            # The conditional interval cannot precede the stated departure.
            # This is a physical scenario constraint, not a historical ETA floor.
            low=max(low,planning_departure_at)
    if high<=now or point-now>dt.timedelta(hours=6):
        return None
    version=(('predeparture-arrival-traffic-v5' if traffic_used else 'predeparture-arrival-v4') if direction=='toschool' else
             'predeparture-history-traffic-v4' if traffic_used else 'predeparture-history-v4')
    estimate={
        'compositionVersion':version,
        'departureAssumedAt':assumed.isoformat() if assumed else None,
        'validUntil':valid_until.isoformat(),
        'roadTrafficUsed':traffic_used,'coverageState':'historical_predeparture',
        'status':'conditional','sampleJourneys':len(selected),
        'uncertaintyState':'sparse_historical_days' if len(selected)<3 else 'provisional_historical_days',
        'googleDrivingMinutes':road/60 if road is not None else None,
        'trafficBaselineJourneys':len(used_paired_days),
    }
    if normal_road is not None:
        estimate.update(
            medianTrafficBaselineMinutes=normal_road/60,trafficDeltaMinutes=road_delta/60,
            includedComponents=['historical_arrival_baseline','forecast_road_anomaly'],
            unsupportedComponents=['bus_specific_traffic_response'],
            uncertaintyState='provisional_matched_traffic_adjustment')
        mapping=normal_mapping
        if mapping is not None:estimate['geofenceMapping']={
            'version':mapping.version,'method':mapping.method,'radiusMeters':mapping.radius_meters,
            'entryLegIndex':mapping.leg_index,'entryLegDistanceFraction':mapping.leg_distance_fraction,
            'suffixDrivingSeconds':mapping.suffix_driving_seconds(traffic_evidence.legs),
            'suffixDwellSeconds':0,
        }
    history_summary={'weekdayJourneys':len(weekday),
        'weekdayUsed':bool(weekday)}
    traffic=_traffic_provenance(base,traffic_evidence,now,max_traffic_age_seconds,
                                used=traffic_used,reason=traffic_reason)
    reason=(traffic_reason if traffic_used else
            'historical_arrival_forecast' if direction=='toschool' else 'departure_unconfirmed_historical_forecast')
    provenance=replace(base or EstimateProvenance(),traffic=traffic,estimate=estimate,status_reason=reason,
        predeparture_history=history_summary,valid_until=valid_until.isoformat())
    return CandidateEvaluation(
        status='point_forecast' if point>now else 'bounds_only',
        method='route_traffic_conditional' if traffic_used else 'historical_arrival_baseline',reason=reason,
        arrival_at=point if point>now else None,low_at=low,high_at=high,
        evidence_at=evidence_at,evidence_status='conditional',
        baseline_applicability=True,comparable_journeys=len(selected),
        history_cutoff_date=day.isoformat(),model_version=version,
        details={'residualJourneys':len(used_paired_days)},provenance=provenance,
    )


def _traffic_geofence_mapping(traffic):
    from stoptime.route_traffic import derive_geofence_mapping
    try:return traffic.geofence_mapping or derive_geofence_mapping(traffic,allow_distance_approximation=True)
    except (AttributeError,TypeError,ValueError):return None


def _aware(value):
    return isinstance(value,dt.datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _positive_number(value):
    try:number=float(value)
    except (TypeError,ValueError,OverflowError):return None
    return number if math.isfinite(number) and number>0 else None


def _fresh_traffic(traffic,now,max_age):
    from stoptime.route_traffic import traffic_relevance_weight
    return traffic_relevance_weight(traffic,now,max_age)>0


def _destination_matches(sample,coordinate):
    lat,lon=sample.get('targetLatitude'),sample.get('targetLongitude')
    return (lat is not None and lon is not None
            and _haversine_miles(lat,lon,*coordinate)<=.02)


def _traffic_provenance(base,traffic,now,max_age,*,used,reason):
    """Keep provider-request evidence raw, including during a cached projection."""
    provenance=dict(base.traffic if base is not None else {})
    if traffic is not None:
        def iso(name):
            value=getattr(traffic,name,None)
            return value.isoformat() if _aware(value) else None
        age=(now-traffic.fetched_at).total_seconds()
        fresh=_fresh_traffic(traffic,now,max_age) and age<=max_age
        provenance.update(state='fresh' if fresh else 'stale',provider='google_routes',
            method='traffic_aware_ordered_route',sourceKind=traffic.origin_kind,
            requestShape='direct_target' if len(traffic.waypoint_ids)==2 else 'ordered_route',
            sourceFixAt=iso('observed_gps_at'),requestedAt=iso('requested_at'),
            fetchedAt=iso('fetched_at'),departureHypothesisAt=iso('departure_hypothesis_at'),
            providerDepartureAt=iso('provider_departure_at'),durationSeconds=traffic.duration_seconds,
            requestDepartureAt=iso('departure_hypothesis_at'))
        if getattr(traffic,'static_duration_seconds',None) is not None:
            provenance['staticDurationSeconds']=traffic.static_duration_seconds
        # This is the raw request hypothesis, never the source-GPS ETA anchor.
        provenance['disposition']='used' if used else 'excluded' if _fresh_traffic(traffic,now,max_age) else 'unavailable'
        from stoptime.route_traffic import traffic_relevance_weight
        provenance.update(ageSeconds=age,influenceWeight=traffic_relevance_weight(traffic,now,max_age))
        if used and not fresh:provenance['state']='limited'
        departure=getattr(traffic,'provider_departure_at',None)
        if (fresh and traffic.origin_kind=='fixed_stop' and getattr(traffic,'provider_departure_explicit',False)
                and _aware(departure) and departure>now and departure==getattr(traffic,'departure_hypothesis_at',None)):
            provenance.update(state='conditional',phase='predeparture_forecast',
                              refresh={'maxAgeSeconds':int(min(1800,max(180,max_age)))})
    else:
        provenance.setdefault('state','unavailable')
        provenance['disposition']='excluded' if provenance.get('state')=='fresh' else 'unavailable'
    provenance['reasonCodes']=[] if used else sorted(set(provenance.get('reasonCodes',[])+[reason]))
    return provenance


def _matched_day_samples(match):
    """One deterministic accepted bus-position sample per completed service day."""
    days={}
    for position,remaining in zip(match.positions,match.remaining_seconds):
        day=str(position.session_id[0])
        rank=(getattr(position,'score',0),position.point.fix_at,
              getattr(position,'index',0),tuple(position.session_id))
        if day not in days or rank<days[day][0]:
            days[day]=(rank,position,float(remaining))
    return [(day,value[1],value[2]) for day,value in sorted(days.items())]


def historical_current_traffic(sample, match, traffic, *, now, progress=None, max_traffic_age_seconds=180, base=None):
    """Weighted bus-history ETA, with an age/relevance-weighted road anomaly.

    Only empirical road pairs adjust a past day; unpaired days keep their bus
    timing. Car travel time never replaces bus timing.
    The historical outcome already targets geofence entry, so no second center
    correction is applied to that outcome.
    """
    from stoptime.route_traffic import traffic_relevance_weight
    from stoptime.route_matching import weighted_quantile
    if (sample.get('arrivalConfirmed') or any(sample.get(k) for k in
        ('assignmentChanged','targetChanged','quarantined','invalidTelemetry'))
        or str(sample.get('identityEvidenceState','')).casefold()!='matched'
        or str(sample.get('telemetryState','')).casefold() not in {'fresh','current','stale','unknown','no_current_fix'}):
        return None
    if (match is None or not match.usable or not _aware(now)
        or not _aware(match.source_fix_at)
        or (now-match.source_fix_at).total_seconds() < 0
        or now.date()!=match.source_fix_at.date()
        or parse_server_time(sample.get('gpsLastUpdate')) != match.source_fix_at):
        return None
    target=sample.get('_targetIdentity') or _target_identity(sample.get('targetLatitude'),sample.get('targetLongitude'),sample.get('targetStopTime'))
    derived=_target_identity(sample.get('targetLatitude'),sample.get('targetLongitude'),sample.get('targetStopTime'))
    if sample.get('_targetIdentity') and derived and target!=derived:return None
    history=_matched_day_samples(match)
    if not history:return None
    current_origin=(sample.get('busLatitude'),sample.get('busLongitude'))
    road=None;fraction=0.0;influence=0.0;spatial=1.0;projected=False
    if traffic is not None:
        coordinates=getattr(traffic,'waypoint_coordinates',())
        source=getattr(traffic,'observed_gps_at',None)
        departure=getattr(traffic,'departure_hypothesis_at',None)
        provider_departure=getattr(traffic,'provider_departure_at',None)
        eligible=(traffic_relevance_weight(traffic,now,max_traffic_age_seconds)>0
            and traffic.origin_kind=='current_fix' and len(traffic.waypoint_ids)==2
            and len(coordinates)==2 and _destination_matches(sample,coordinates[-1])
            and _aware(source) and source <= traffic.requested_at <= traffic.fetched_at
            and source.date()==match.source_fix_at.date()
            and _aware(departure) and _aware(provider_departure)
            and source <= departure <= now and source <= provider_departure <= now
            and abs((departure-provider_departure).total_seconds())<=30)
        if eligible:
            influence=traffic_relevance_weight(traffic,now,max_traffic_age_seconds)
            projected=(source==match.source_fix_at)
            same_progress=(progress is not None and progress.fix_at==match.source_fix_at
                and source <= match.source_fix_at
                and all(getattr(traffic,name,None) is not None
                    and getattr(progress,name,None)==getattr(traffic,name)
                    for name in ('journey_id','target_id','route_id')))
            if same_progress and progress.provider_match_state=='validated_projection':
                candidate=progress.provider_leg_fraction
                if (progress.provider_leg_index==0 and isinstance(candidate,(int,float))
                    and math.isfinite(candidate) and 0<=candidate<=1):
                    fraction=float(candidate);projected=True
            elif same_progress and progress.provider_match_state=='stationary_match':
                projected=True
            if not projected:
                # Local road conditions remain weakly informative near the old
                # source even when its geometry cannot locate the current bus.
                if None in current_origin:influence=0.0
                else:
                    distance=_haversine_miles(*current_origin,*coordinates[0])
                    spatial=1/(1+(distance/.25)**2)
                    influence*=spatial
            duration=_positive_number(traffic.duration_seconds)
            if duration is not None and projected:road=duration*(1-fraction)
            # No staticDuration fallback here: it is free-flow time, so
            # duration-minus-static is all congestion, which matched bus
            # history already contains (late by about the delta in Oct 2026).
    adjusted=[];weights=[];paired=0;deltas=[]
    for _,position,remaining in history:
        previous_road=None
        p=position.point
        if road is not None and None not in current_origin:
            fetched=getattr(p,'traffic_fetched_at',None);fix=getattr(p,'traffic_source_fix_at',None)
            lat=getattr(p,'traffic_source_latitude',None);lon=getattr(p,'traffic_source_longitude',None)
            candidate=_positive_number(getattr(p,'traffic_duration_seconds',None))
            if (candidate is not None and _aware(fetched) and _aware(fix)
                and lat is not None and lon is not None
                and getattr(p,'traffic_provider',None)=='google_routes'
                and getattr(p,'traffic_method',None)=='traffic_aware'
                and getattr(p,'traffic_destination_identity',None)==target
                and 0 <= (fetched-fix).total_seconds() <= 180
                and abs((p.fix_at-fix).total_seconds()) <= 180
                and _haversine_miles(p.latitude,p.longitude,lat,lon)<=.12
                and _haversine_miles(*current_origin,lat,lon)<=.12):
                previous_road=candidate
        delta=0.0
        if previous_road is not None:
            delta=(road-previous_road)*influence;paired+=1
        adjusted.append(max(0,remaining+delta));deltas.append(delta)
        weights.append(getattr(position,'evidence_weight',1.0))
    traffic_used=paired>0
    reason='matched_history_with_current_road_traffic' if paired else 'matched_historical_remaining'
    anchor=match.source_fix_at
    seconds=weighted_quantile(adjusted,weights,.5)
    point=anchor+dt.timedelta(seconds=seconds)
    mixed=getattr(match,'route_variant_state','consistent')=='mixed'
    buffer=max(30.0,min(60.0,(road if road is not None else seconds)*.05))
    if len(history)<3:buffer=max(buffer,120/len(history))
    # Reduced road relevance increases uncertainty while preserving the guess.
    buffer+=max((abs(delta) for delta in deltas),default=0)*(1-influence)
    gps_age=(now-match.source_fix_at).total_seconds()
    buffer+=max(0,gps_age-MAX_FRESH_FIX_AGE_SECONDS)*.5
    low=anchor+dt.timedelta(seconds=max(0,min(seconds,weighted_quantile(adjusted,weights,.1 if mixed else .2))-buffer))
    high=anchor+dt.timedelta(seconds=max(seconds,weighted_quantile(adjusted,weights,.9 if mixed else .8))+buffer)
    status='overdue_arrival_unknown' if high<=now else 'point_forecast' if point>now else 'bounds_only'
    if status=='overdue_arrival_unknown':reason='route_window_passed_without_arrival'
    provenance=_traffic_provenance(base,traffic,now,max_traffic_age_seconds,used=traffic_used,reason=reason)
    if traffic is not None:
        provenance.update(influenceWeight=influence,ageSeconds=max(0,(now-traffic.fetched_at).total_seconds()))
        if traffic_used and (influence<1 or not projected):provenance['state']='limited'
    estimate={'compositionVersion':'matched-history-traffic-v5',
        'anchorAt':anchor.isoformat(), 'selectedRemainingSeconds':seconds,
        'aggregationRule':'weighted_quantile_adjusted_v4', 'departureBasis':'not_used',
        'roadTrafficUsed':traffic_used,'coverageState':'matched_historical_remaining','status':'current',
        'sampleJourneys':len(history),'trafficBaselineJourneys':paired,
        'googleDrivingMinutes':road/60 if road is not None else None,
        'trafficDeltaMinutes':weighted_quantile(deltas,weights,.5)/60,
        'includedComponents':['matched_bus_history']+(['empirical_road_anomaly'] if paired else []),
        'uncertaintyState':'mixed_route_history' if mixed else 'provisional_weighted_history'}
    provenance=replace(base or EstimateProvenance(),traffic=provenance,estimate=estimate,status_reason=reason)
    return CandidateEvaluation(status=status,
        method='route_traffic_current' if traffic_used else 'route_history_current',reason=reason,
        arrival_at=point if status=='point_forecast' else None,low_at=low,high_at=high,
        evidence_at=match.source_fix_at,fix_at=match.source_fix_at,
        evidence_status='expired' if status=='overdue_arrival_unknown' else 'limited' if mixed or len(history)<3 or gps_age>MAX_FRESH_FIX_AGE_SECONDS or (traffic_used and influence<1) else 'current',
        route_variant_state=getattr(match,'route_variant_state','consistent'),
        comparable_journeys=len(history),history_cutoff_date=match.history_cutoff_date,
        model_version='matched-history-traffic-v5',details={'residualJourneys':paired},provenance=provenance)
