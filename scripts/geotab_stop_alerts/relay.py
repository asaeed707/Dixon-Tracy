"""GitHub email relay: recheck Geotab; never print fleet data or email bodies."""
import os
import re
import hashlib
from datetime import datetime, timezone
from email.message import EmailMessage
from monitor import API, RECIPIENT, collect, dt, send_smtp, stop_token, transmit, working


def main():
    if os.environ.get('GITHUB_RUN_ATTEMPT','1') != '1':
        print('Rerun suppressed to prevent duplicate email.')
        return
    requested = dt(os.environ['REQUESTED_AT'])
    now = datetime.now(timezone.utc)
    if not 0 <= (now-requested).total_seconds() <= 600:
        print('Request expired; no email sent.')
        return
    cfg = dict(os.environ)
    if not RECIPIENT or ',' in RECIPIENT or '\n' in RECIPIENT or '\r' in RECIPIENT:
        raise ValueError('Single recipient configuration required')
    if hashlib.sha256(RECIPIENT.encode()).hexdigest() != '241d43b23728ad01805681728b8a74bd7210b4aff70c6e1fcd861aa57cdbe3d3':
        raise ValueError('Recipient does not match the approved address')
    if not all(cfg.get(k) for k in ['SMTP_HOST','SMTP_USERNAME','SMTP_PASSWORD']):
        raise ValueError('Email configuration incomplete')
    if os.environ.get('TEST_DELIVERY')=='true':
        msg = EmailMessage()
        msg['From']=cfg.get('EMAIL_FROM') or cfg['SMTP_USERNAME']
        msg['To']=RECIPIENT
        msg['Subject']='TEST: Geotab outside-zone stop alerts'
        msg.set_content('This is a delivery test for your requested Geotab stop alerts.\n\n'
                        'Schedule: Monday-Friday, 5 AM-5 PM Pacific.\n'
                        'Threshold: more than 15 minutes stopped outside all approved zones.\n'
                        'Engine on and off both count. OFF and Sleeper statuses are excluded.\n'
                        'One email per qualifying stop. New zones are approved automatically.\n\n'
                        'This test is not a driver alert. The monitor is activated separately after this test passes.\n')
        transmit(msg,cfg)
    else:
        token=os.environ.get('STOP_TOKEN','')
        if not re.fullmatch('[a-f0-9]{64}',token):raise ValueError('Invalid stop token')
        if not working(now):
            print('Outside working hours; no email sent.')
            return
        events,_=collect(API(),now)
        event=next((e for e in events if stop_token(e)==token),None)
        if not event or not working(datetime.now(timezone.utc)) or (datetime.now(timezone.utc)-now).total_seconds()>120:
            print('Stop no longer qualifies; no email sent.')
            return
        send_smtp(event,cfg)
    with open(os.environ['GITHUB_OUTPUT'],'a') as output:
        output.write('accepted=true\n')
    print('SMTP accepted the email for the configured recipient.')


if __name__=='__main__':
    try:
        main()
    except Exception as error:
        print('Email job failed: '+type(error).__name__)
        raise SystemExit(1)
