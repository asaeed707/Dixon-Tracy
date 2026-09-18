"""Outside-zone stop monitor. Default is read-only; --send explicitly enables email."""
import argparse
import collections
import fcntl
import hashlib
import json
import math
import os
import smtplib
import sqlite3
import ssl
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo
from geotab_api import API, read_env

ROOT = Path(__file__).resolve().parent
PACIFIC = ZoneInfo('America/Los_Angeles')
RECIPIENT = os.environ.get('EMAIL_TO', '')
REPO = 'asaeed707/Dixon-Tracy'
WORKFLOW = 'geotab-stop-email.yml'
GH = str(Path.home()/'.local/bin/gh')
DUTY = ['OFF', 'SB', 'ON', 'D', 'PC', 'YM', 'WT']


def dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def entity_id(value):
    return value.get('id') if isinstance(value, dict) else value


def duration(value):
    h, m, s = value.split(':')
    days = 0
    if '.' in h:
        days, h = h.split('.')
    return int(days) * 86400 + int(h) * 3600 + int(m) * 60 + float(s)


def working(now):
    local = now.astimezone(PACIFIC)
    return local.weekday() < 5 and 5 <= local.hour < 17


def active(item, now):
    return (not item.get('activeFrom') or dt(item['activeFrom']) <= now) and (
        not item.get('activeTo') or now < dt(item['activeTo']))


def inside(x, y, points):
    """Ray casting; polygon edges count as approved locations."""
    result = False
    for a, b in zip(points, points[1:] + points[:1]):
        ax, ay, bx, by = a['x'], a['y'], b['x'], b['y']
        cross = (x-ax)*(by-ay)-(y-ay)*(bx-ax)
        if abs(cross) < 1e-10 and min(ax,bx)-1e-10 <= x <= max(ax,bx)+1e-10 and min(ay,by)-1e-10 <= y <= max(ay,by)+1e-10:
            return True
        if (ay > y) != (by > y) and x < (bx-ax)*(y-ay)/(by-ay)+ax:
            result = not result
    return result


def validate_zones(zones):
    if not zones:
        raise ValueError('No approved zones returned; suppress all alerts')
    for z in zones:
        if z.get('geometryType') not in (None, 'Polygon') or len(z.get('points', [])) < 3:
            raise ValueError('Unsupported zone geometry; suppress all alerts')
        for p in z['points']:
            if not all(isinstance(p.get(k), (int, float)) and math.isfinite(p[k]) for k in ['x', 'y']):
                raise ValueError('Invalid zone coordinates')


def prefilter(status, device, zones, now):
    if not device or not active(device, now): return 'inactive_asset'
    groups = {entity_id(g) for g in device.get('groups', [])}
    if 'GroupVehicleId' not in groups or 'GroupTrailerId' in groups: return 'not_vehicle'
    if status.get('isDriving') is not False or status.get('speed', 0) != 0: return 'moving'
    if not status.get('isDeviceCommunicating'): return 'not_communicating'
    age = (now-dt(status['dateTime'])).total_seconds()
    if age < -60 or age > 300: return 'stale_telemetry'
    if status.get('isHistoricLastDriver') or entity_id(status.get('driver')) in (None, 'UnknownDriverId', 'NoDriverId'): return 'unverified_driver'
    x, y = status.get('longitude'), status.get('latitude')
    if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in [x,y]) or not (-180 <= x <= 180 and -90 <= y <= 90) or (x == 0 and y == 0): return 'invalid_position'
    if any(inside(x,y,z['points']) for z in zones): return 'approved_zone'
    if duration(status['currentStateDuration']) <= 900: return 'short_stop'
    return None


def qualify(status, trip, logs, now):
    driver = entity_id(status['driver'])
    if not trip or entity_id(trip.get('driver')) != driver: return None, 'trip_driver_mismatch'
    stop = dt(trip['stop'])
    if stop > now or (trip.get('nextTripStart') and dt(trip['nextTripStart']) <= now): return None, 'trip_ended_or_moving'
    # Cross-check the stop timer with the latest trip; do not extrapolate stale data.
    observed = dt(status['dateTime']) - timedelta(seconds=duration(status['currentStateDuration']))
    if abs((observed-stop).total_seconds()) > 180: return None, 'stop_time_mismatch'
    valid = [l for l in logs if entity_id(l.get('driver')) == driver and l.get('status') in DUTY
             and not l.get('isIgnored') and l.get('state', 'Active') == 'Active' and dt(l['dateTime']) <= now]
    valid.sort(key=lambda l: (dt(l['dateTime']), l.get('sequence', '')))
    if not valid: return None, 'unknown_duty'
    latest = valid[-1]
    if latest['status'] in ['OFF', 'SB', 'PC']: return None, 'excluded_duty'
    if latest['status'] not in ['ON', 'D', 'YM']: return None, 'unsupported_duty'
    if (now-dt(latest['dateTime'])).total_seconds() > 86400: return None, 'stale_duty'
    local = now.astimezone(PACIFIC)
    since = max(stop, local.replace(hour=5,minute=0,second=0,microsecond=0).astimezone(timezone.utc))
    # Any excluded interval resets the qualifying clock; require a later active-duty record.
    excluded = [i for i,l in enumerate(valid) if l['status'] not in ['ON','D','YM'] and dt(l['dateTime']) >= since]
    if excluded:
        i = excluded[-1]
        following = valid[i+1:]
        if not following: return None, 'excluded_duty'
        since = max(since, dt(following[0]['dateTime']))
    # Boundary OFF/SB preceding stop also needs an active-duty resumption.
    prior = [l for l in valid if dt(l['dateTime']) <= since]
    if not prior or prior[-1]['status'] not in ['ON','D','YM']:
        resumes = [l for l in valid if dt(l['dateTime']) > since and l['status'] in ['ON','D','YM']]
        if not resumes: return None, 'unknown_duty_at_stop'
        since = dt(resumes[0]['dateTime'])
    if (now-since).total_seconds() <= 900: return None, 'short_eligible_stop'
    key = entity_id(status['device']) + ':' + trip['stop']
    return {'key': key, 'device_id':entity_id(status['device']), 'driver_id':driver,
            'stop_start':trip['stop'], 'eligible_since':since.isoformat(),
            'duration_minutes':round((now-since).total_seconds()/60,1),
            'latitude':status['latitude'],'longitude':status['longitude'],
            'duty_status':latest['status'],'observed_at':status['dateTime']}, None


def collect(api, now):
    reasons = collections.Counter()
    zones = [z for z in api.get('Zone') if active(z,now)]
    validate_zones(zones)
    devices = {d['id']:d for d in api.get('Device', resultsLimit=5000)}
    statuses = api.get('DeviceStatusInfo')
    events = []
    for s in statuses:
        device = devices.get(entity_id(s['device']))
        reason = prefilter(s, device, zones, now)
        if reason:
            reasons[reason] += 1
            continue
        trips = api.get('Trip', search={'deviceSearch':{'id':device['id']},
                        'fromDate':(now-timedelta(days=2)).isoformat(), 'toDate':now.isoformat(),
                        'includeOverlappedTrips':True}, resultsLimit=25000)
        trip = max(trips, key=lambda t:dt(t['start'])) if trips else None
        if trip and trip.get('stopPoint') and any(inside(trip['stopPoint']['x'],trip['stopPoint']['y'],z['points']) for z in zones):
            reasons['approved_stop_point'] += 1
            continue
        logs = api.get('DutyStatusLog', search={'userSearch':{'id':entity_id(s['driver'])},
                      'fromDate':(now-timedelta(days=2)).isoformat(), 'toDate':now.isoformat(),
                      'includeBoundaryLogs':True, 'statuses':DUTY}, resultsLimit=50000)
        event, reason = qualify(s, trip, logs, now)
        if reason:
            reasons[reason] += 1
        else:
            event['vehicle'] = device['name']
            events.append(event)
    return events, {'checked_at':now.isoformat(), 'active_zones':len(zones),
                    'status_records':len(statuses),'suppressed':dict(reasons),
                    'qualifying_stops':len(events)}


def database(path):
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE IF NOT EXISTS deliveries (stop_key TEXT PRIMARY KEY, status TEXT, updated_at TEXT)')
    columns = {r[1] for r in db.execute('PRAGMA table_info(deliveries)')}
    for column in ['request_id','run_url']:
        if column not in columns:
            db.execute('ALTER TABLE deliveries ADD COLUMN '+column+' TEXT')
    db.commit()
    return db


def claim(db, key):
    try:
        db.execute('INSERT INTO deliveries (stop_key,status,updated_at) VALUES (?, ?, ?)', (key,'reserved',datetime.now(timezone.utc).isoformat()))
        db.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def stop_token(event):
    return hashlib.sha256(event['key'].encode()).hexdigest()


def dispatch_email(event=None, request_id=None):
    request_id = request_id or str(uuid.uuid4())
    payload = {'ref':'main','inputs':{'request_id':request_id,
               'stop_token':stop_token(event) if event else '',
               'test_delivery':'false' if event else 'true',
               'requested_at':datetime.now(timezone.utc).isoformat()}}
    result = subprocess.run([GH,'api','repos/'+REPO+'/actions/workflows/'+WORKFLOW+'/dispatches',
                             '--input','-'],input=json.dumps(payload),text=True,capture_output=True,timeout=45)
    if result.returncode: raise RuntimeError('Email workflow dispatch failed')
    return request_id


def reconcile(db):
    pending = list(db.execute("SELECT stop_key,request_id FROM deliveries WHERE status IN ('queued','dispatch_uncertain') AND request_id IS NOT NULL"))
    if not pending: return
    result = subprocess.run([GH,'api','repos/'+REPO+'/actions/workflows/'+WORKFLOW+'/runs?per_page=100'],
                            text=True,capture_output=True,timeout=30)
    if result.returncode: raise RuntimeError('Could not verify email workflow status')
    runs = json.loads(result.stdout)['workflow_runs']
    for key, request_id in pending:
        run = next((r for r in runs if r.get('display_title')=='Geotab stop email / '+request_id),None)
        if not run: continue
        status = 'queued'
        if run['status']=='completed':
            if run['conclusion']=='success':
                jobs = subprocess.run([GH,'api','repos/'+REPO+'/actions/runs/'+str(run['id'])+'/jobs'],
                                      text=True,capture_output=True,timeout=30)
                if jobs.returncode: raise RuntimeError('Could not verify email outcome')
                steps = [s for j in json.loads(jobs.stdout)['jobs'] for s in j.get('steps',[])]
                status = 'accepted' if any(s['name']=='Email accepted by SMTP' and s.get('conclusion')=='success' for s in steps) else 'suppressed_before_send'
            else: status = 'delivery_failed'
        db.execute('UPDATE deliveries SET status=?,run_url=?,updated_at=? WHERE stop_key=?',
                   (status,run['html_url'],datetime.now(timezone.utc).isoformat(),key))
    db.commit()


def send_smtp(event, cfg):
    required = ['SMTP_HOST','SMTP_USERNAME','SMTP_PASSWORD']
    if not all(cfg.get(k) for k in required): raise RuntimeError('SMTP configuration incomplete')
    msg = EmailMessage()
    msg['From'] = cfg.get('EMAIL_FROM') or cfg['SMTP_USERNAME']
    msg['To'] = RECIPIENT
    msg['Subject'] = 'Geotab stop alert: ' + event['vehicle'] + ' outside approved zones'
    digest = hashlib.sha256(event['key'].encode()).hexdigest()
    msg['Message-ID'] = '<geotab-stop-' + digest + '@materialtransport.com>'
    msg.set_content('Vehicle: '+event['vehicle']+'\nDriver ID: '+event['driver_id']+
        '\nEligible stop duration: '+str(event['duration_minutes'])+' minutes'+
        '\nStop began: '+dt(event['stop_start']).astimezone(PACIFIC).isoformat()+
        '\nDuty status: '+event['duty_status']+'\nOutside all current approved zones.'+
        '\nLast telemetry: '+dt(event['observed_at']).astimezone(PACIFIC).isoformat()+
        '\nLocation: https://www.google.com/maps?q='+str(event['latitude'])+','+str(event['longitude'])+
        '\n\nPlease review this stop with dispatch; this alert does not establish its reason.')
    transmit(msg,cfg)


def transmit(msg,cfg):
    port = int(cfg.get('SMTP_PORT') or '587')
    cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with cls(cfg['SMTP_HOST'],port,timeout=30,**({'context':ssl.create_default_context()} if port==465 else {})) as smtp:
        if port != 465: smtp.starttls(context=ssl.create_default_context())
        smtp.login(cfg['SMTP_USERNAME'],cfg['SMTP_PASSWORD'])
        refused = smtp.send_message(msg)
        if refused: raise RuntimeError('Recipient rejected')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--send',action='store_true')
    p.add_argument('--loop',action='store_true')
    p.add_argument('--smtp-config',default='~/.geotab-alerts.env')
    p.add_argument('--backend',choices=['smtp','github'],default='smtp')
    args = p.parse_args()
    os.umask(0o077)
    runtime = ROOT/'runtime'; runtime.mkdir(exist_ok=True)
    lock = (runtime/'monitor.lock').open('w')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db = database(runtime/'deliveries.sqlite3')
    if args.send and args.backend=='smtp':
        cfg = read_env(args.smtp_config)
        if not all(cfg.get(k) for k in ['SMTP_HOST','SMTP_USERNAME','SMTP_PASSWORD']):
            raise RuntimeError('SMTP configuration incomplete; monitor not activated')
    while True:
        now = datetime.now(timezone.utc)
        report = {'checked_at':now.isoformat(), 'send_enabled':args.send, 'working_hours':working(now)}
        try:
            if args.send and args.backend=='github': reconcile(db)
            if working(now):
                api = API()
                events, details = collect(api, now)
                report.update(details)
                report['emails_accepted'] = 0
                report['emails_queued'] = 0
                if args.send and events:
                    # Refresh all eligibility immediately before email, including zones and duty status.
                    fresh_time = datetime.now(timezone.utc)
                    fresh, _ = collect(api, fresh_time)
                    keys = {e['key'] for e in events}
                    events = [e for e in fresh if e['key'] in keys]
                    now = fresh_time
                for event in events:
                    if not args.send: continue
                    # Recheck schedule and fresh eligibility before reserving/sending.
                    if not working(datetime.now(timezone.utc)): break
                    if (datetime.now(timezone.utc)-now).total_seconds() > 120:
                        raise RuntimeError('Collection too old; suppress alerts')
                    if not claim(db,event['key']): continue
                    request_id = str(uuid.uuid4())
                    if args.backend=='github':
                        db.execute('UPDATE deliveries SET request_id=? WHERE stop_key=?',(request_id,event['key']))
                        db.commit()
                    try:
                        if args.backend=='github':dispatch_email(event,request_id)
                        else:send_smtp(event,cfg)
                    except Exception:
                        # Do not resend uncertain SMTP outcomes automatically: avoids duplicates.
                        db.execute('UPDATE deliveries SET status=? WHERE stop_key=?',('dispatch_uncertain' if args.backend=='github' else 'delivery_uncertain',event['key']))
                        db.commit()
                        raise
                    db.execute('UPDATE deliveries SET status=? WHERE stop_key=?',('queued' if args.backend=='github' else 'accepted',event['key']))
                    db.commit()
                    report['emails_queued' if args.backend=='github' else 'emails_accepted'] += 1
            report['ok'] = True
        except Exception as exc:
            report.update(ok=False, error_type=type(exc).__name__)
        report['backend'] = args.backend
        report['deliveries_needing_review'] = db.execute("SELECT count(*) FROM deliveries WHERE status NOT IN ('accepted','queued','suppressed_before_send')").fetchone()[0]
        temp = runtime/'health.tmp'
        temp.write_text(json.dumps(report,indent=2)+'\n');temp.replace(runtime/'health.json')
        print(json.dumps(report),flush=True)
        if not args.loop: return 0 if report['ok'] else 1
        time.sleep(60)


if __name__ == '__main__':
    raise SystemExit(main())
