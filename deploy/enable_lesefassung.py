"""Enable the separate reading-version feature without replacing transcripts."""
import datetime
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

root=Path('/mnt/App-Data/soundcore');app=root/'review-app'
# Genau diese Dateien werden gesichert und aus dem Staging übernommen.
RELEASE=['review_server.py','review_ui.html','lesefassung.py']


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
    """docker restart kehrt vor dem Laden des Codes zurück; erst der Healthcheck zählt."""
    ende=time.monotonic()+timeout;status='?'
    while time.monotonic()<ende:
        status=subprocess.run(['docker','inspect','-f','{{if .State.Health}}{{.State.Health.Status}}{{else}}ohne{{end}}',container],
                              capture_output=True,text=True).stdout.strip()
        if status=='healthy':return
        if status in ('unhealthy','ohne'):break
        time.sleep(5)
    raise SystemExit(f'{container} nicht gesund (Status: {status}); Sicherung: {backup}')


staged=app/'reading-staged'
staging_pruefen(staged)
backup=root/'config'/('lesefassung-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
backup.mkdir(mode=0o700)
for name in RELEASE+['.env']:
    if (app/name).exists():shutil.copy2(app/name,backup/name);os.chmod(backup/name,0o600)
for name in RELEASE:
    shutil.copy2(staged/name,app/name);os.chmod(app/name,0o644)
env=app/'.env';lines=[line for line in env.read_text().splitlines() if not line.startswith('GROQ_LESEFASSUNG_MODELL=')]
atomar_schreiben(env,'\n'.join(lines+['GROQ_LESEFASSUNG_MODELL=qwen/qwen3.8-27b'])+'\n',0o600,(568,568))
subprocess.run(['docker','restart','soundcore-review'],check=True,stdout=subprocess.DEVNULL)
warte_auf_gesund('soundcore-review',backup)
print('Lesefassung aktiviert; Sicherung:',backup.name)
