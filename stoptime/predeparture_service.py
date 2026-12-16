"""Application-side periodic historical and optional future-traffic forecasts.

The page and parent publisher only read these emitted results. Approved trip
metadata is saved by the collector, not inferred from whichever CSV looks newest.
"""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
from pathlib import Path
import plistlib
import stat
import sqlite3
import subprocess
import sys
import tempfile
import time

from stoptime.household import household
from stoptime.household import zone
from stoptime.school_calendar import calendar_decision_from_file
from stoptime.forecasting import ForecastIssuancePolicy, OutlookResult, future_traffic_max_age_seconds
from stoptime.credentials import keychain_get_google_api_key, read_google_api_key_file
from stoptime.errors import StopTimeError
from stoptime.run_state import CollectorLease, CollectorLeaseUnavailable, CollectorRunState, read_run_state
from stoptime.route_acquisition import RouteTrafficController
from stoptime.route_plan import load_private_route_plans, select_route_plan
from stoptime.history import HistoryModel
from stoptime.journal import Journal
from stoptime.attempts import AttemptConfig, record_prediction_attempt
from dataclasses import replace

from stoptime.eta_policy import apply_provenance, evaluate_route_eta, outlook_from_evaluation, target_identity_hash
from stoptime.evidence import freeze_runtime_sources
from stoptime.predeparture import historical_predeparture

freeze_runtime_sources()

UTC=dt.timezone.utc
CONTEXT_FIELDS=('route_label','run_label','tripType','_targetIdentity','targetLatitude','targetLongitude','targetStopTime','originLatitude','originLongitude','originStopTime')
NAMES={'toSchool':'morning','fromSchool':'afternoon'}
COLLECTOR_ACTIVE_SECONDS=90


def stamp(value):
    if not isinstance(value,str):return None
    try:
        date=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
        return date.astimezone(UTC) if date.utcoffset() is not None else None
    except ValueError:return None


def read_private(path):
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
    with os.fdopen(fd) as handle:
        info=os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_uid!=os.getuid():
            raise ValueError('Expected an owner-only regular file')
        raw=handle.read(65537)
        if len(raw)>65536:raise ValueError('State file too large')
        value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('State must be an object')
        return value


def write_private(path, value):
    path=Path(path)
    if path.is_symlink() or path.parent.is_symlink():raise ValueError('Unsafe state path')
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as handle:
        os.fchmod(handle.fileno(),0o600)
        json.dump(value,handle,separators=(',',':'),allow_nan=False)
        handle.flush();os.fsync(handle.fileno());temporary=handle.name
    os.replace(temporary,path)


def save_context(sample, assignment_hash, data_dir, *, now=None, traffic_settings=None):
    direction=''.join(c for c in str(sample.get('tripType','')).lower() if c.isalnum())
    direction={'toschool':'toSchool','fromschool':'fromSchool'}.get(direction)
    if direction is None or not assignment_hash:return
    now=now or dt.datetime.now(UTC)
    value={'verifiedAt':now.astimezone(UTC).isoformat(),'assignmentTargetHash':assignment_hash,
           'direction':direction,'sample':{k:sample.get(k) for k in CONTEXT_FIELDS}}
    if traffic_settings is not None:
        # No credential enters this file. Only the already-approved local
        # opt-in and acquisition settings survive an authenticated refresh.
        value['trafficSettings']={key:traffic_settings.get(key) for key in
            ('enabled','routePlan','stateFile','intervalSeconds','maxRequests','profile','googleApiKeyFile')}
    write_private(Path(data_dir)/f'{NAMES[direction]}-prediction-context.json',value)


def read_approved_context(data_dir, direction, assignment_hash, *, now=None):
    """Return a fresh owner-only approved context for an exact trip identity."""
    if direction not in NAMES or not isinstance(assignment_hash, str) or not assignment_hash:
        return None
    now=(now or dt.datetime.now(UTC)).astimezone(UTC)
    try:
        context=read_private(Path(data_dir)/f'{NAMES[direction]}-prediction-context.json')
        verified=stamp(context.get('verifiedAt'))
        if (context.get('direction')!=direction
            or context.get('assignmentTargetHash')!=assignment_hash
            or verified is None or not 0<=(now-verified).total_seconds()<=7*86400
            or not isinstance(context.get('sample'),dict)):
            return None
        return context
    except (OSError,ValueError,KeyError,TypeError):
        return None


def _preauth_failure_without_identity(run):
    if (run.get('phase')!='failed' or run.get('assignmentTargetHash') is not None
        or run.get('apiResponses')!=0 or run.get('lastSuccessfulApiAt') is not None):
        return False
    return run.get('exitReason') in {'credentials_unavailable','fatal_error'}


def preauth_schedule_fallback(data_dir, direction, assignment_hash=None, *, now=None):
    """Return only the approved target schedule for a safe pre-auth failure.

    This is a schedule, not an arrival prediction. The collector must have
    failed before identity binding and the schedule comes only from a recently
    verified owner-only prediction context.
    """
    if direction not in NAMES:
        return None
    now=(now or dt.datetime.now(UTC)).astimezone(UTC)
    data_dir=Path(data_dir)
    try:
        run=read_run_state(data_dir/f'{NAMES[direction]}-state.json') or read_run_state(data_dir/f'{direction}-state.json')
        day=now.astimezone(zone()).date().isoformat()
        if (run is None or run.get('serviceDate')!=day or run.get('direction')!=direction
            or not _preauth_failure_without_identity(run)):
            return None
        context_path=data_dir/f'{NAMES[direction]}-prediction-context.json'
        raw=read_private(context_path)
        context_hash=raw.get('assignmentTargetHash')
        expected_hash=assignment_hash if assignment_hash is not None else context_hash
        context=read_approved_context(data_dir,direction,expected_hash,now=now)
        if context is None or context_hash!=expected_hash:
            return None
        if not planning_allowed(data_dir,direction,expected_hash,now,retain_aged=True):
            return None
        calendar_path=data_dir/'service-calendar.json'
        if calendar_path.exists():
            try:calendar=calendar_decision_from_file(calendar_path,now,NAMES[direction])
            except (OSError,ValueError,TypeError):return None
            if calendar.get('status') in {'no_service','early_release'}:
                return None
        sample=context['sample']
        clock=sample.get('targetStopTime')
        if not isinstance(clock,str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',clock):
            return None
        hour,minute=(int(part) for part in clock.split(':'))
        scheduled=dt.datetime.combine(now.astimezone(zone()).date(),dt.time(hour,minute),zone())
        return {'direction':direction,'serviceDate':day,'targetStopTime':clock,
                'scheduledAt':scheduled.isoformat()}
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        return None


def collector_running(data_dir, direction):
    """True while a watch collector holds this direction's state-file lease.

    The collector holds the lease for its whole run, so this does not depend on
    how recently it finished a cycle; a slow cycle once let planning in between.
    """
    try:
        with CollectorLease(Path(data_dir)/f'{NAMES[direction]}-state.json'):
            return False
    except CollectorLeaseUnavailable:
        return True


def planning_allowed(data_dir, direction, assignment_hash, now, *, retain_aged=False):
    """Current source safety evidence always overrides an earlier planning context."""
    from stoptime.run_state import read_run_state
    data_dir=Path(data_dir)
    run=read_run_state(data_dir/f'{NAMES[direction]}-state.json') or read_run_state(data_dir/f'{direction}-state.json')
    day=now.astimezone(zone()).date().isoformat()
    if not run or run.get('serviceDate')!=day:return True
    if run.get('direction')!=direction:return False
    run_hash=run.get('assignmentTargetHash')
    missing_hash_preauth=(retain_aged and run_hash is None and _preauth_failure_without_identity(run))
    if run_hash!=assignment_hash and not missing_hash_preauth:return False
    if missing_hash_preauth:
        context=read_approved_context(data_dir,direction,assignment_hash,now=now)
        if context is None:return False
        calendar_path=data_dir/'service-calendar.json'
        if calendar_path.exists():
            try:calendar=calendar_decision_from_file(calendar_path,now,NAMES[direction])
            except (OSError,ValueError,TypeError):return False
            if calendar.get('status') in {'no_service','early_release'}:return False
    if run.get('arrivalConfirmed') or run.get('exitReason') in {'no_service','schedule_skip','cancelled','canceled'}:return False
    if not retain_aged and run.get('phase') not in {'planning','starting','tracking'} and run.get('exitReason')!='one_shot':return False
    updated=stamp(run.get('updatedAt'))
    if updated is None or now<updated:return False
    if not retain_aged and run.get('phase')!='planning' and run.get('exitReason')!='one_shot' and not 0<=(now-updated).total_seconds()<=90:return False
    stage=run.get('routeStageState') or {}
    if stage.get('departureAt') or stage.get('invalidationReason'):return False
    if run.get('lastTelemetryState') in {'invalid','quarantined'}:return False
    hard={'mismatch','mismatched','invalid','quarantined'}
    path=data_dir/'observations.sqlite3'
    if path.exists() and run.get('journeyId'):
        journal=Journal(path,read_only=True)
        try:
            if journal.confirmed_arrival_outcome(run['journeyId'],day,direction):return False
            # The live collector owns the estimate while it is evaluating, including its own
            # stale-GPS fallback; a planning issue in between would replace a newer live one.
            collector_at=journal.latest_collector_attempt_at(run['journeyId'],day,direction)
            if collector_at is not None and 0<=(now-collector_at).total_seconds()<=COLLECTOR_ACTIVE_SECONDS:return False
            envelope=journal.current_eta_result(run['journeyId'],day,direction,'geofence',now=now)
            current=(envelope or {}).get('currentOutlook') or {}
            if (current.get('currentState')=='current' and current.get('method') in {
                'route_traffic_current','route_history_current','historical_route',
                'movement_adjusted_route','cold_start_movement','google_traffic',
                'traffic_adjusted_route','traffic_plus_stop_dwell'}):return False
            observation=journal.latest_received_observation(direction,service_date=day,journey_id=run['journeyId'])
            if observation:
                lifecycle=(observation.get('provenance') or {}).get('lifecycle') or {}
                if observation.get('identity_evidence_state') in hard or observation.get('arrival_confirmed'):return False
                if any(lifecycle.get(k) for k in ('quarantined','assignmentChanged','targetChanged','arrivalConfirmed')):return False
                if observation.get('prediction_state') in {'blocked','invalid','quarantined'} and observation.get('prediction_blocked_reason') not in {'no_current_fix','gps_stale','traffic_stale','insufficient_route_baseline','awaiting_route_credible_fixes'}:return False
                issued=observation.get('issued_at')
                if issued and journal._adjudications.is_excluded(run['journeyId'],day,direction,issued):return False
        finally:journal.close()
    return True


def planning_traffic(data_dir, context, sample, learner, journey_id, *, now, fixed_clock=False,
                     google_api_key_file=None):
    """Use the collector's own lease, persisted budget and fixed-route cache.

    The service can own a planning state before collection, but never opens a
    second acquisition loop alongside an active collector or rewrites its health.
    """
    from stoptime.eta_policy import target_identity_hash
    settings=context.get('trafficSettings')
    if (context.get('direction')!='toSchool' or now.astimezone(zone()).time()<household().predeparture_cutoff_time
        or not isinstance(settings,dict) or settings.get('enabled') is not True):
        return None
    try:
        interval=float(settings.get('intervalSeconds') or 180)
        maximum=int(settings.get('maxRequests') or 48)
        profile=str(settings.get('profile') or 'disabled')
        if (not math.isfinite(interval) or not 60<=interval<=86400 or not 1<=maximum<=48
                or profile not in {'disabled','constrained','leg-traffic-v1'}):return None
        route_path=Path(settings['routePlan']) if settings.get('routePlan') else None
        entries=load_private_route_plans(route_path)
        state_path=Path(settings['stateFile']) if settings.get('stateFile') else Path(data_dir)/'morning-state.json'
        # Planning and the installed collector must share the same local state
        # authority; a configuration from some other data directory is ineligible.
        if state_path.resolve().parent!=Path(data_dir).resolve():return None
        with CollectorLease(state_path):
            if not planning_allowed(data_dir,'toSchool',context['assignmentTargetHash'],now):return None
            prior=read_run_state(state_path)
            if prior and prior.get('serviceDate')==sample['serviceDate']:
                if prior.get('phase')!='planning' and prior.get('exitReason')!='one_shot':return None
                journey_id=prior['journeyId']
            selection=select_route_plan(sample,journey_id=journey_id,
                target_id=target_identity_hash(sample.get('_targetIdentity')) or '',
                explicit_entries=entries,learner=learner,service_timezone=zone())
            if (selection.plan is None or selection.plan.stops[0].departure_floor_at is None
                    or selection.plan.stops[0].departure_floor_at<=now):return None
            configured_key_file=(google_api_key_file if google_api_key_file is not None
                else settings.get('googleApiKeyFile'))
            if configured_key_file is not None:
                try:key=read_google_api_key_file(Path(configured_key_file))
                except StopTimeError:return None
            else:
                key=os.environ.get("GOOGLE_MAPS_API_KEY") or keychain_get_google_api_key()
            if not key:return None
            state=CollectorRunState(state_path,**({"now":lambda:now.isoformat()} if fixed_clock else {}))
            owned=state.start_planning(journey_id=journey_id,service_date=sample['serviceDate'],
                direction='toSchool',assignment_target_hash=context['assignmentTargetHash'])
            if owned is None:return None
            controller=RouteTrafficController(api_key=key,enabled=True,
                interval_seconds=interval,max_requests=maximum,profile=profile,run_state=state,
                forecast_departure=True,poll_interval_seconds=300)
            acquired=controller.acquire(selection,now=now,identity_state='missing')
            return selection,acquired,owned
    except (OSError,ValueError,TypeError,StopTimeError,CollectorLeaseUnavailable):
        return None


def emit(data_dir, *, now=None, google_api_key_file=None):
    """Issue at most one immutable planning forecast per five-minute slot."""
    fixed_clock = now is not None
    data_dir=Path(data_dir);now=(now or dt.datetime.now(UTC)).astimezone(UTC)
    local=now.astimezone(zone());day=local.date().isoformat();written=0
    for direction,name in NAMES.items():
        try:
            context=read_private(data_dir/f'{name}-prediction-context.json')
            verified=stamp(context.get('verifiedAt'))
            if context.get('direction')!=direction or verified is None or not 0<=(now-verified).total_seconds()<=7*86400:continue
            # The live collector owns the estimate for its whole run.
            if collector_running(data_dir,direction):continue
            if not planning_allowed(data_dir,direction,context.get('assignmentTargetHash'),now):continue
            calendar_path=data_dir/'service-calendar.json'
            calendar=calendar_decision_from_file(calendar_path,now,name) if calendar_path.exists() else {'status':'unknown','known':False}
            if calendar.get('status') in {'no_service','early_release'}:continue
            if local.weekday()>=5 and not calendar.get('known'):continue
            cache_path=data_dir/f'{name}-predeparture.json'
            try: previous=read_private(cache_path)
            except (OSError,ValueError):previous={}
            previous_at=stamp(previous.get('issuedAt'))
            if previous_at and 0<=(now-previous_at).total_seconds()<300 and previous.get('assignmentTargetHash')==context.get('assignmentTargetHash'):
                cached = previous.get('outlook')
                if isinstance(cached, dict):
                    try:
                        cached_outlook = OutlookResult.from_dict(cached)
                        cached_id = cached_outlook.outlook_id
                        sample = dict(context.get('sample') or {})
                        sample.update(serviceDate=day, direction=direction)
                        record_prediction_attempt(
                            data_dir/'observations.sqlite3', producer='predeparture_cached_slot',
                            attempted_at=now, outlook=cached_outlook,
                            decision={"shouldIssue": False, "statusReason": "cached_slot_suppression",
                                      "opportunityKey": (cached_outlook.trigger or {}).get('opportunityKey'),
                                      "existingOutlookId": cached_id},
                            sample=sample, history_model=None,
                            config=AttemptConfig(poll_interval_seconds=60),
                            scope={"serviceDate": day, "direction": direction,
                                   "journeyId": cached_outlook.journey_id, "targetEvent": "geofence",
                                   "targetIdentityHash": target_identity_hash(sample.get('_targetIdentity'))},
                        )
                    except (OSError, ValueError, TypeError, KeyError):
                        pass
                continue
            if not isinstance(context.get('sample'),dict):continue
            sample=dict(context['sample'])
            sample.update(serviceDate=day,direction=direction,telemetryState='no_current_fix',identityEvidenceState='missing')
            model=HistoryModel.from_csv(data_dir/f'{name}.csv',local_timezone=zone())
            evaluation=historical_predeparture(sample,model.learning,now=now)
            if evaluation is not None:
                apply_provenance(sample,evaluation);valid_until=evaluation.provenance.valid_until
            if evaluation is None:
                try:
                    record_prediction_attempt(
                        data_dir/'observations.sqlite3', producer='predeparture_unavailable',
                        attempted_at=now, outlook=None,
                        decision={"shouldIssue": False, "statusReason": "evaluation_unavailable",
                                  "opportunityKey": None, "causes": []},
                        sample=sample, history_model=model,
                        runtime_callables={
                            "predeparture.historical_predeparture": historical_predeparture,
                            "predeparture.history.from_csv": HistoryModel.from_csv,
                        },
                        config=AttemptConfig(poll_interval_seconds=60),
                        scope={"serviceDate": day, "direction": direction, "journeyId": None,
                               "targetEvent": "geofence",
                               "targetIdentityHash": target_identity_hash(sample.get('_targetIdentity'))},
                    )
                except (OSError, ValueError, TypeError, KeyError):
                    pass
                continue
            digest=hashlib.sha256((day+direction+context['assignmentTargetHash']).encode()).hexdigest()[:24]
            journey='planning-'+digest
            sample['observedAt']=now.isoformat()
            optional=planning_traffic(data_dir,context,sample,model.learning,journey,now=now,fixed_clock=fixed_clock,google_api_key_file=google_api_key_file)
            if optional is not None:
                selection,acquired,journey=optional
                evaluated_at=now if fixed_clock else dt.datetime.now(UTC)
                scenario=evaluate_route_eta(sample,selection,acquired,now=evaluated_at,
                    max_traffic_age_seconds=180,learner=model.learning)
                if scenario.method in {'historical_arrival_baseline','route_traffic_conditional'} and scenario.high_at is not None:
                    # The scenario supersedes the plain result but inherits the history
                    # summary and validity window it does not itself compute.
                    scenario=replace(scenario,provenance=scenario.provenance.overlay(evaluation.provenance))
                    evaluation=scenario;sample=dict(sample);apply_provenance(sample,scenario)
                    valid_until=scenario.provenance.valid_until
                    if scenario.method=='route_traffic_conditional':
                        valid_until=min(stamp(valid_until),acquired.evidence.provider_departure_at).isoformat()
                now=evaluated_at
            slot=f'sched:{journey}:geofence:{int(now.timestamp()//300)}'
            outlook=outlook_from_evaluation(evaluation,sample,journey_id=journey,direction=direction,
                 issued_at=now,trigger='scheduled',causes=['scheduled'],opportunity_key=slot)
            decision=ForecastIssuancePolicy().decide(outlook,['scheduled'],now)
            # A collector that started during this evaluation now owns the journey.
            if collector_running(data_dir,direction):continue
            record_prediction_attempt(
                data_dir/'observations.sqlite3', producer='predeparture', attempted_at=now,
                outlook=outlook, decision=decision, sample=sample, history_model=model,
                evaluation=evaluation,
                route_selection=optional[0] if optional is not None else None,
                traffic_result=optional[1] if optional is not None else None,
                runtime_callables={
                    "predeparture.historical_predeparture": historical_predeparture,
                    "predeparture.evaluate_route_eta": evaluate_route_eta,
                    "predeparture.outlook_from_evaluation": outlook_from_evaluation,
                    "predeparture.policy.decide": ForecastIssuancePolicy.decide,
                    "predeparture.history.from_csv": HistoryModel.from_csv,
                },
                config=AttemptConfig(traffic_enabled=optional is not None,
                                     traffic_max_age_seconds=180, poll_interval_seconds=60),
                decision_inputs={"optionalTrafficScenarioUsed": optional is not None,
                                 "journeyId": journey},
            )
            journal=Journal(data_dir/'observations.sqlite3')
            try:
                saved=journal.record_outlook(outlook,decision)
                persisted=journal.outlook_by_id(saved['outlookId'],now=now)
            finally:journal.close()
            if not persisted:continue
            write_private(cache_path,{'serviceDate':day,'direction':direction,
              'assignmentTargetHash':context['assignmentTargetHash'],'contextVerifiedAt':context['verifiedAt'],
              'issuedAt':persisted['issuedAt'],'validUntil':valid_until,'outlook':persisted})
            written+=int(saved['inserted'])
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
            # Do not emit from malformed/missing context or leak its contents.
            continue
    # Own fixed-time reminders on this existing 60-second application heartbeat,
    # after ordinary forecasts. Reminders never acquire provider data.
    from stoptime.reminders import emit_reminders
    emit_reminders(data_dir, now=now if fixed_clock else None)
    # Optional area context runs after time-sensitive reminders. A provider or
    # weather-storage failure must never abort forecast/notification work.
    try:
        from stoptime.weather import emit_weather
        emit_weather(data_dir, now=now if fixed_clock else None)
    except Exception:
        pass
    return written


def read_emitted(data_dir, direction, *, now=None, assignment_hash=None, retain_aged=False):
    now=(now or dt.datetime.now(UTC)).astimezone(UTC)
    try:value=read_private(Path(data_dir)/f'{NAMES[direction]}-predeparture.json')
    except (OSError,ValueError,KeyError):return None
    issued=stamp(value.get('issuedAt'))
    verified=stamp(value.get('contextVerifiedAt'))
    valid_until=stamp(value.get('validUntil'))
    if (value.get('direction')!=direction or value.get('serviceDate')!=now.astimezone(zone()).date().isoformat()
        or valid_until is None or not retain_aged and now>=valid_until
        or issued is None or issued>now or issued.astimezone(zone()).date()!=now.astimezone(zone()).date()
        or not retain_aged and (now-issued).total_seconds()>=600
        or verified is None or not 0<=(now-verified).total_seconds()<=7*86400
        or assignment_hash and assignment_hash!=value.get('assignmentTargetHash')):return None
    if not planning_allowed(data_dir,direction,value.get('assignmentTargetHash'),now,retain_aged=retain_aged):return None
    outlook=value.get('outlook')
    if not isinstance(outlook,dict) or outlook.get('method') not in {'historical_arrival_baseline','route_traffic_conditional'}:return None
    if (outlook.get('direction') not in {None,direction}
        or outlook.get('serviceDate') not in {None,value['serviceDate']}
        or stamp(outlook.get('issuedAt'))!=issued):return None
    if outlook.get('method')=='route_traffic_conditional':
        traffic=(outlook.get('provenance') or {}).get('traffic') or {}
        allowance=future_traffic_max_age_seconds(traffic,now)
        fetched=stamp(traffic.get('fetchedAt'))
        if fetched is None or fetched>now:return None
        if not retain_aged and (allowance is None or (now-fetched).total_seconds()>allowance):return None
    if retain_aged and (now>=valid_until or (now-issued).total_seconds()>=600):
        outlook={**outlook,'currentState':'expired','evidenceStatus':'limited','statusReason':'last_useful_estimate','evidenceReused':True}
    return outlook


def install(data_dir, *, google_api_key_file=None):
    label=household().agent_label('predeparture')
    destination=Path.home()/'Library/LaunchAgents'/f'{label}.plist'
    arguments=[sys.executable,'-m','stoptime.predeparture_service','--data-dir',str(Path(data_dir).resolve()),'--watch']
    if google_api_key_file is not None:
        arguments.extend(['--google-api-key-file',str(google_api_key_file)])
    value={'Label':label,'ProgramArguments':arguments,
           'WorkingDirectory':str(Path(__file__).resolve().parent.parent),'RunAtLoad':True,'KeepAlive':True,
           'StandardOutPath':'/dev/null','StandardErrorPath':'/dev/null'}
    if destination.is_symlink():raise ValueError('Unsafe launch agent path')
    error_path=Path(data_dir).resolve()/'predeparture-errors.log'
    error_fd=os.open(error_path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|getattr(os,'O_NOFOLLOW',0),0o600)
    os.fchmod(error_fd,0o600);os.close(error_fd)
    value['StandardErrorPath']=str(error_path)
    with tempfile.NamedTemporaryFile(dir=destination.parent,delete=False) as handle:
        os.fchmod(handle.fileno(),0o600);handle.write(plistlib.dumps(value));temporary=handle.name
    os.replace(temporary,destination)
    domain=f'gui/{os.getuid()}'
    subprocess.run(['launchctl','bootout',f'{domain}/{label}'],capture_output=True,check=False)
    subprocess.run(['launchctl','bootstrap',domain,str(destination)],capture_output=True,check=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir',type=Path,default=Path.home()/'.local/share/stop-time')
    parser.add_argument('--google-api-key-file',type=Path,help='Read Google Routes API key from an owner-only file.')
    parser.add_argument('--watch',action='store_true');parser.add_argument('--install',action='store_true')
    args=parser.parse_args()
    if args.install:install(args.data_dir,google_api_key_file=args.google_api_key_file);print('Installed application forecast service.');return
    while True:
        count=emit(args.data_dir,google_api_key_file=args.google_api_key_file)
        if not args.watch:print(json.dumps({'forecastsEmitted':count}));return
        time.sleep(60)

if __name__=='__main__':main()
