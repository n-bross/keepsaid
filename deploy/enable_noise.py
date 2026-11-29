"""Auf dem NAS: getestetes Review-Image aktivieren, Datenbanken vorher sichern."""
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import yaml
import subprocess
from pathlib import Path


def stagen(ziel,text,mode=0o600):
    """Temporärdatei im Zielverzeichnis mit fertigen Rechten; veröffentlicht wird per os.replace."""
    fd,temp=tempfile.mkstemp(dir=ziel.parent,prefix='.'+ziel.name+'.')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as handle:handle.write(text);handle.flush();os.fsync(handle.fileno())
        os.chmod(temp,mode)
    except BaseException:
        Path(temp).unlink(missing_ok=True);raise
    return Path(temp)


root=Path('/mnt/App-Data/soundcore')
config=json.loads(subprocess.check_output(['midclt','call','app.config','soundcore']))
backup=root/'config'/('noise-rollout-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
backup.mkdir(mode=0o700)
(backup/'app-config.json').write_text(json.dumps(config))
os.chmod(backup/'app-config.json',0o600)
shutil.copy2(root/'config/compose.yaml',backup/'compose.yaml')
review=config['services']['review']
review['image']='soundcore-review:rnnoise-v1'
if '--neu-alle' not in review['command']:
    review['command'].append('--neu-alle')
compose=root/'config/compose.yaml'
staged=stagen(compose,yaml.safe_dump(config,sort_keys=False))
# Review-Schreibzugriffe für die ganze Sicherung anhalten: die Datenbanken gehören zusammen
# (Korrekturen in stimmen.sqlite3 passen nur zum Stand in neutranskription.sqlite3).
subprocess.run(['docker','stop','soundcore-review'],check=True,stdout=subprocess.DEVNULL)
try:
    for path in (root/'review-state').glob('*.sqlite3'):
        with sqlite3.connect(f'file:{path}?mode=ro',uri=True) as source,sqlite3.connect(backup/path.name) as target:
            source.backup(target)
        os.chmod(backup/path.name,0o600)
    # Der Container bleibt als unprivilegierter Benutzer mit schreibgeschütztem Code/Daten-Mount bestehen.
    # app.update erzeugt den Review-Container neu und startet ihn.
    result=subprocess.run(['midclt','call','--job','app.update','soundcore',json.dumps({'custom_compose_config':config})],capture_output=True)
    (backup/'deploy-result.log').write_bytes(result.stdout+result.stderr)
    os.chmod(backup/'deploy-result.log',0o600)
    if result.returncode:
        raise SystemExit('App-Update fehlgeschlagen; Details liegen im geschützten Backup.')
except BaseException:
    staged.unlink(missing_ok=True)
    # Alten Review-Dienst wieder starten (bestmöglich), damit kein Ausfall bleibt.
    subprocess.run(['docker','start','soundcore-review'],stdout=subprocess.DEVNULL)
    raise
# Erst nach erfolgreichem App-Update veröffentlichen.
os.replace(staged,compose)
print('Review-Image mit Sprachfilter aktiviert; Sicherung:',backup.name)
