"""Back up live review code/state, enable Moss jobs, and restart only review."""
import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

root=Path('/mnt/App-Data/soundcore')
app=root/'review-app'
# Genau diese Dateien werden gesichert und aus dem Staging übernommen.
RELEASE=['review_server.py','review_ui.html','wortzeiten.py','hoerfassungen.py','mosslaeufe.py']


def staging_pruefen(staged):
    """Vor jeder Änderung: alle erwarteten Dateien da, nichts Unerwartetes dabei."""
    vorhanden={f.name for f in staged.iterdir()} if staged.is_dir() else set()
    fehlend=[n for n in RELEASE if not (staged/n).is_file()]
    fremd=sorted(vorhanden-set(RELEASE))
    if fehlend or fremd:
        raise SystemExit(f'Staging unvollständig/unerwartet: fehlt {fehlend}, unerwartet {fremd}. Nichts geändert.')


def atomar_schreiben(ziel,text,mode,owner=None):
    """Im selben Verzeichnis stagen, Rechte setzen, dann per os.replace veröffentlichen."""
    fd,temp=tempfile.mkstemp(dir=ziel.parent,prefix='.'+ziel.name+'.')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as handle:handle.write(text);handle.flush();os.fsync(handle.fileno())
        os.chmod(temp,mode)
        if owner:os.chown(temp,*owner)
        os.replace(temp,ziel)
    except BaseException:
        Path(temp).unlink(missing_ok=True);raise


def warte_auf_gesund(container,backup,timeout=300):
    """docker start kehrt vor dem Laden des Codes zurück; erst der Healthcheck zählt."""
    ende=time.monotonic()+timeout;status='?'
    while time.monotonic()<ende:
        status=subprocess.run(['docker','inspect','-f','{{if .State.Health}}{{.State.Health.Status}}{{else}}ohne{{end}}',container],
                              capture_output=True,text=True).stdout.strip()
        if status=='healthy':return
        if status in ('unhealthy','ohne'):break
        time.sleep(5)
    raise SystemExit(f'{container} nicht gesund (Status: {status}); Sicherung: {backup}')


staged=app/'moss-staged'
staging_pruefen(staged)
backup=root/'config'/('moss-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
backup.mkdir(mode=0o700)
# Review während der Sicherung anhalten, damit alle Datenbanken denselben Stand zeigen.
subprocess.run(['docker','stop','soundcore-review'],check=True,stdout=subprocess.DEVNULL)
try:
    for name in RELEASE+['.env']:
        if (app/name).exists():shutil.copy2(app/name,backup/name)
    for file in (root/'review-state').glob('*.sqlite3'):
        with sqlite3.connect(f'file:{file}?mode=ro',uri=True) as src,sqlite3.connect(backup/file.name) as dst:src.backup(dst)
    for f in backup.iterdir():os.chmod(f,0o600)
    # Staged and syntax-checked files are copied before the single service start.
    for name in RELEASE:
        shutil.copy2(staged/name,app/name);os.chmod(app/name,0o644)
    env=app/'.env'
    lines=[s for s in env.read_text().splitlines() if not s.startswith(('SOUNDCORE_MOSS=','SOUNDCORE_AUTO_WORTZEITEN='))]
    atomar_schreiben(env,'\n'.join(lines+['SOUNDCORE_MOSS=1','SOUNDCORE_AUTO_WORTZEITEN=0'])+'\n',0o600,(568,568))
    audio=root/'review-state/mossformer';audio.mkdir(exist_ok=True);os.chown(audio,568,568)
finally:
    subprocess.run(['docker','start','soundcore-review'],check=True,stdout=subprocess.DEVNULL)
warte_auf_gesund('soundcore-review',backup)
print('MossFormer2 aktiviert. Backup:',backup.name)
