#!/usr/bin/env python3
"""Runs on the VPS from a private deployment bundle. No S-UI database writes."""
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener
import uuid

INCLUDE = '    include /etc/nginx/cdn-subscription/*.location;'


def run(*args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        # Nginx diagnostics/config may include a request token. Do not echo them.
        raise RuntimeError('Command failed: ' + args[0])
    return result.stdout


def atomic_write(path, body, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.'+path.name+'-', dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)


def patch_nginx(text):
    if INCLUDE.strip() in text:
        return text
    marker = '    # --- CDN relay (vless-ws via Cloudflare) ---'
    if text.count(marker) != 1 or 'server_name nongliba.cc;' not in text:
        raise ValueError('Unexpected nginx layout; inspect config manually')
    return text.replace(marker, INCLUDE+'\n\n'+marker)


def preflight(folder, module, config):
    plan=json.loads((folder/'plan.json').read_text())
    live=Path(plan['nginx_config'])
    updated=patch_nginx(live.read_text())
    module.read_pool(folder/'pool.json')
    connection=sqlite3.connect('file:/usr/local/s-ui/db/s-ui.db?mode=ro',uri=True)
    try:
        row=connection.execute("SELECT id,options,out_json FROM inbounds WHERE tag='vless-ws-in'").fetchone()
        if not row:raise ValueError('CDN inbound missing')
        inbound_id,options,out=row
        options=json.loads(options)
        if options.get('transport',{}).get('path')!=config['ws_path']:
            raise ValueError('CDN path mismatch')
        if json.loads(out).get('tls',{}).get('server_name')!=config['domain']:
            raise ValueError('CDN domain mismatch')
        with tempfile.TemporaryDirectory() as temporary:
            candidate=dict(config,pool_path=str(folder/'pool.json'),state_path=temporary+'/state.sqlite3')
            adapter=module.Adapter(candidate)
            for client in config['clients']:
                row=connection.execute('SELECT enable,config,inbounds FROM clients WHERE name=?',(client,)).fetchone()
                if not row or not row[0] or inbound_id not in json.loads(row[2]):
                    raise ValueError('Client not enabled for CDN')
                identity=adapter.fetch_identity(client)
                if identity!=json.loads(row[1]).get('vless',{}).get('uuid'):
                    raise ValueError('Live client and subscription UUID differ')
    finally:
        connection.close()
    return live, updated.encode()


def check_service(config, module):
    opener=build_opener(ProxyHandler({}))
    headers=None
    for client in config['clients']:
        primaries=[]
        for _ in range(2):
            path='/sub-cdn/'+client+'?'+urlencode({'token':config['token'],'device':'default'})
            with opener.open('http://127.0.0.1:2097'+path,timeout=10) as response:
                body=response.read(1048576)
                headers=response.headers
            identity=module.extract_uuid(body)
            import base64
            from urllib.parse import urlsplit
            primaries.append(urlsplit(base64.b64decode(body).decode().splitlines()[0]).hostname)
            if not identity or 'no-store' not in headers.get('Cache-Control',''):
                raise ValueError('Invalid subscription response')
        if primaries[0]==primaries[1]:raise ValueError('IP rotation did not advance')


def main():
    if os.geteuid()!=0:raise SystemExit('Root is required to install the service')
    folder=Path(sys.argv[1]).resolve()
    config=json.loads((folder/'config.json').read_text())
    spec=importlib.util.spec_from_file_location('subscription',folder/'subscription.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    Path('/run/lock').mkdir(exist_ok=True)
    with open('/run/lock/sb-cdn-subscription.lock','w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        live,new_nginx=preflight(folder,module,config)
        files={Path('/opt/cdn-subscription/subscription.py'):(folder/'subscription.py',0o644),
               Path('/etc/cdn-subscription/config.json'):(folder/'config.json',0o600),
               Path('/etc/cdn-subscription/pool.json'):(folder/'pool.json',0o644),
               Path('/etc/nginx/cdn-subscription/cdn-subscription.location'):(folder/'cdn-subscription.location',0o644),
               Path('/etc/systemd/system/cdn-subscription.service'):(folder/'cdn-subscription.service',0o644)}
        unit='cdn-subscription.service'
        active=subprocess.run(['systemctl','is-active','--quiet',unit]).returncode==0
        enabled=subprocess.run(['systemctl','is-enabled','--quiet',unit],capture_output=True).returncode==0
        backup=Path('/var/backups/nongli-cdn')/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8])
        backup.mkdir(mode=0o700,parents=True)
        originals={}
        for index,path in enumerate([*files,live]):
            originals[path]=(path.read_bytes(),path.stat().st_mode&0o777) if path.exists() else None
            if path.exists():shutil.copy2(path,backup/str(index))
        (backup/'manifest.json').write_text(json.dumps({str(path): {'backup':str(index),'existed':originals[path] is not None} for index,path in enumerate(originals)},indent=2))
        (backup/'manifest.json').chmod(0o600)
        try:
            for path,(source,mode) in files.items():atomic_write(path,source.read_bytes(),mode)
            atomic_write(live,new_nginx,originals[live][1])
            run('systemd-analyze','verify','/etc/systemd/system/cdn-subscription.service')
            run('nginx','-t')
            run('systemctl','daemon-reload')
            run('systemctl','restart',unit)
            for attempt in range(12):
                try:
                    check_service(config,module)
                    break
                except (OSError,ValueError):
                    if attempt==11:raise
                    time.sleep(.5)
            run('systemctl','reload','nginx')
            run('systemctl','enable',unit)
            print('Installed CDN subscription on 127.0.0.1:2097; nginx reloaded; S-UI unchanged')
            print('Backup:',backup)
        except Exception:
            subprocess.run(['systemctl','stop',unit],capture_output=True)
            for path,previous in originals.items():
                if previous:atomic_write(path,*previous)
                elif path.exists():path.unlink()
            subprocess.run(['systemctl','daemon-reload'],capture_output=True)
            if active:subprocess.run(['systemctl','start',unit],capture_output=True)
            if not enabled:subprocess.run(['systemctl','disable',unit],capture_output=True)
            restored=subprocess.run(['nginx','-t'],capture_output=True).returncode==0
            if restored:restored=subprocess.run(['systemctl','reload','nginx'],capture_output=True).returncode==0
            print('Deployment failed; prior files restored. nginx restored:',restored)
            print('Backup:',backup)
            raise SystemExit(1)


if __name__=='__main__':main()
