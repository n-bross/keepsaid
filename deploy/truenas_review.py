"""Auf TrueNAS ausführen, nachdem Code und SQLite-Snapshots bereitliegen."""
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import yaml


def midclt(*args):
    return json.loads(subprocess.check_output(['midclt', 'call', *args]))


def temp_neben(ziel):
    fd, temp = tempfile.mkstemp(dir=ziel.parent, prefix='.' + ziel.name + '.')
    os.close(fd)
    return Path(temp)


def atomar_kopieren(quelle, ziel, mode, owner=None):
    """Erst vollständig im Zielverzeichnis vorbereiten, dann per os.replace veröffentlichen."""
    temp = temp_neben(ziel)
    try:
        shutil.copy2(quelle, temp)
        if owner:
            os.chown(temp, *owner)
        os.chmod(temp, mode)
        os.replace(temp, ziel)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def atomar_schreiben(ziel, text, mode, owner=None):
    temp = temp_neben(ziel)
    try:
        with open(temp, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if owner:
            os.chown(temp, *owner)
        os.chmod(temp, mode)
        os.replace(temp, ziel)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


root = Path('/mnt/App-Data/soundcore')
config = midclt('app.config', 'soundcore')
stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
backup = root / 'config' / ('review-backup-' + stamp)
backup.mkdir(mode=0o700)
(backup / 'compose.json').write_text(json.dumps(config, indent=2))
os.chmod(backup / 'compose.json', 0o600)
serve_path = root / 'config/tailscale/serve.json'
shutil.copy2(serve_path, backup / 'serve.json')
shutil.copy2(root / 'config/compose.yaml', backup / 'compose.yaml')

state = root / 'review-state'
state.mkdir(exist_ok=True)
os.chown(state, 568, 568)
for name in ['stimmen.sqlite3', 'titel.sqlite3']:
    target = state / name
    if not target.exists():
        # Spätere Läufe überspringen vorhandene Dateien: nur fertig vorbereitete veröffentlichen.
        atomar_kopieren(root / 'review-app' / ('initial-' + name), target, 0o600, (568, 568))

config['services']['review'] = {
    'image': 'soundcore-review:rnnoise-v1',
    'pull_policy': 'never',
    'container_name': 'soundcore-review',
    'restart': 'unless-stopped',
    'user': '568:568',
    'network_mode': 'service:tailscale',
    'depends_on': {'tailscale': {'condition': 'service_healthy'}},
    'entrypoint': ['python3'],
    'command': ['/app/review_server.py', '--daten', '/daten', '--db',
                '/state/stimmen.sqlite3', '--referenzen', '/app/sprecher_profile.json',
                '--base-path', '/review', '--neu-alle'],
    'volumes': [str(root / 'review-app') + ':/app:ro',
                str(state) + ':/state', '/mnt/Storage/soundcore:/daten:ro'],
    'read_only': True,
    'tmpfs': ['/tmp:rw,noexec,nosuid,size=64m'],
    'cap_drop': ['ALL'],
    'security_opt': ['no-new-privileges:true'],
    'mem_limit': '512m',
    'healthcheck': {'test': ['CMD', 'python3', '-c',
        'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8765/",timeout=5).read(1)'],
        'interval': '30s', 'timeout': '10s', 'retries': 3},
}
serve = json.loads(serve_path.read_text())
for site in serve['Web'].values():
    site['Handlers']['/review/'] = {'Proxy': 'http://127.0.0.1:8765'}
serve_text = json.dumps(serve, indent=2) + '\n'
# Vor dem Veröffentlichen prüfen, dass das Ergebnis gültig ist und die Route enthält.
if any(site['Handlers'].get('/review/') != {'Proxy': 'http://127.0.0.1:8765'}
       for site in json.loads(serve_text)['Web'].values()):
    raise SystemExit('serve.json ungültig; nichts geändert.')
serve_stat = serve_path.stat()
serve_rechte = (serve_stat.st_mode & 0o7777, (serve_stat.st_uid, serve_stat.st_gid))
compose_staged = temp_neben(root / 'config/compose.yaml')
try:
    # compose.yaml schon jetzt mit 0600 vorbereiten (mkstemp legt 0600 an), veröffentlicht wird erst danach.
    compose_staged.write_text(yaml.safe_dump(config, sort_keys=False), encoding='utf-8')
    atomar_schreiben(serve_path, serve_text, *serve_rechte)
    # TrueNAS verwaltet die Erweiterung dauerhaft, auch nach App-Updates/Neustarts.
    result = subprocess.run(['midclt', 'call', '--job', 'app.update', 'soundcore',
        json.dumps({'custom_compose_config': config})], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('TrueNAS app.update fehlgeschlagen: ' + result.stderr[-3000:])
except BaseException:
    compose_staged.unlink(missing_ok=True)
    atomar_kopieren(backup / 'serve.json', serve_path, *serve_rechte)
    raise
# Erst nach erfolgreichem App-Update veröffentlichen.
os.replace(compose_staged, root / 'config/compose.yaml')
print('Review-Service eingerichtet. Konfigurationsbackup:', backup)
