"""Small HTTPS-only client. Secrets stay in the existing private runtime file."""
import json
import os
import shlex
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen


def read_env(path):
    result = {}
    for line in Path(path).expanduser().read_text().splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.removeprefix('export ').split('=', 1)
            parts = shlex.split(value, comments=True)
            result[key.strip()] = parts[0] if parts else ''
    return result


class API:
    def __init__(self, path='~/.dispatcher-dashboard.env'):
        cfg = dict(os.environ) if all(os.environ.get(k) for k in ['GEOTAB_USERNAME','GEOTAB_PASSWORD','GEOTAB_DATABASE']) else read_env(path)
        host = cfg.get('GEOTAB_SERVER', 'my.geotab.com')
        self.host = urlparse(host if '://' in host else 'https://' + host).netloc
        self.credentials = None
        result = self.call('Authenticate', userName=cfg['GEOTAB_USERNAME'],
                           password=cfg['GEOTAB_PASSWORD'], database=cfg['GEOTAB_DATABASE'])
        if result.get('path') not in (None, 'ThisServer'):
            host = result['path']
            self.host = urlparse(host if '://' in host else 'https://' + host).netloc
        self.credentials = result['credentials']

    def call(self, method, **params):
        if self.credentials:
            params['credentials'] = self.credentials
        req = Request('https://' + self.host + '/apiv1',
                      data=json.dumps({'method': method, 'params': params}).encode(),
                      headers={'Content-Type': 'application/json'})
        with urlopen(req, timeout=30) as response:
            body = json.load(response)
        if 'error' in body:
            # Avoid logging server responses that might echo credential-bearing requests.
            raise RuntimeError('Geotab API rejected ' + method)
        return body['result']

    def get(self, typename, **params):
        rows = self.call('Get', typeName=typename, **params)
        limit = params.get('resultsLimit', 50000)
        if len(rows) >= limit:
            raise RuntimeError('Result limit reached for ' + typename + '; refusing incomplete data')
        return rows
