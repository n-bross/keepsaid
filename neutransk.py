"""Dauerhafter Neulauf mit Rauschfilter, kurzen Dateien zuerst und getrennten Textfassungen."""
import hashlib
import json
import math
import secrets
import sqlite3
import subprocess
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from rauschfilter import VERSION, ffmpeg, filterkette
from wortzeiten import Wortzeiten, gueltige_woerter, naht_woerter

class Uebernommen(Exception):
    pass


REZEPT = VERSION + ':whisper-large-v3:de:chunks240-v1'


class Neutranskription:
    def __init__(self, pfad):
        self.pfad = Path(pfad)
        self.wakeup = threading.Event()
        self.start_lock = threading.Lock()
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (name TEXT PRIMARY KEY, basis TEXT, datei TEXT,
                dauer REAL, status TEXT, fortschritt INTEGER DEFAULT 0, daten TEXT, aktiv TEXT,
                geschuetzt INTEGER DEFAULT 0, fehler TEXT, versuch_ab REAL DEFAULT 0, versuch TEXT)''')
            # Versuchs-ID: jeder Schreibzugriff eines Workers gilt nur seinem eigenen Auftrag.
            if 'versuch' not in {r[1] for r in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN versuch TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS teile (name TEXT, basis TEXT, start INTEGER,
                daten TEXT, PRIMARY KEY(name,basis,start))''')
            db.execute("UPDATE jobs SET status='wartet' WHERE status IN ('laeuft','kontingent')")
        self.thread = None

    @contextmanager
    def db(self):
        # Commit bzw. Rollback wie bisher, die Verbindung aber deterministisch schließen.
        with closing(sqlite3.connect(self.pfad, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    @staticmethod
    def dauer_proben(datei):
        probe=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','json',str(datei)],timeout=30))
        dauer=float(probe['format']['duration'])
        if not math.isfinite(dauer) or dauer<=0:
            raise ValueError('Audiodauer ist ungültig.')
        return dauer

    @staticmethod
    def basis(datei):
        return hashlib.sha256((Wortzeiten.basis(datei)+REZEPT).encode()).hexdigest()

    def einreihen(self, name, datei, dauer):
        basis = self.basis(datei)
        with self.db() as db:
            row = db.execute('SELECT basis FROM jobs WHERE name=?',(name,)).fetchone()
            if row and row['basis'] == basis:
                return
            db.execute('INSERT OR REPLACE INTO jobs(name,basis,datei,dauer,status) VALUES (?,?,?,?,?)',
                       (name,basis,str(datei),dauer or 0,'wartet'))
            db.execute('DELETE FROM teile WHERE name=? AND basis!=?',(name,basis))
        self.wakeup.set()

    def starten(self):
        # Aus dem threaded HTTP-Handler erreichbar: höchstens ein Queue-Worker.
        with self.start_lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self.arbeiten,daemon=True,name='neu-transkribieren')
                self.thread.start()

    def statistik(self):
        with self.db() as db:
            zahlen = {r['status']:r['anzahl'] for r in db.execute('SELECT status,COUNT(*) anzahl FROM jobs GROUP BY status')}
            kurz = db.execute('SELECT COUNT(*) FROM jobs WHERE dauer<=600 AND status=?',('bereit',)).fetchone()[0]
        return {'gesamt':sum(zahlen.values()),'fertig':zahlen.get('bereit',0),'kurze_fertig':kurz,
                'lokal':zahlen.get('lokal',0),'laeuft':zahlen.get('laeuft',0)+zahlen.get('lokal',0),'wartet':zahlen.get('wartet',0),
                'kontingent':zahlen.get('kontingent',0),'fehler':zahlen.get('fehler',0)}

    def lokal_uebernehmen(self):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._abgelaufene_freigeben(db)
            row=db.execute("SELECT * FROM jobs WHERE status IN ('wartet','kontingent') ORDER BY CASE status WHEN 'wartet' THEN 0 ELSE 1 END,dauer,name LIMIT 1").fetchone()
            if not row:
                return None
            token=secrets.token_urlsafe(24)
            # Der Lease-Token ist keine Anbieter-Zugangsdaten; er schützt die Arbeitsübernahme.
            db.execute("UPDATE jobs SET status='lokal',fehler=?,versuch_ab=?,versuch=? WHERE name=?",(token,time.time()+21600,token,row['name']))
            return {'name':row['name'],'basis':row['basis'],'token':token,'datei':Path(row['datei']).name,'dauer':row['dauer']}

    @staticmethod
    def _abgelaufene_freigeben(db):
        # Abgelaufene lokale Leases zurückholen und den alten Token nicht als Fehlertext stehen lassen.
        db.execute("UPDATE jobs SET status='wartet',fehler=NULL,versuch=NULL WHERE status='lokal' AND versuch_ab<?",(time.time(),))

    def lokal_ergebnis(self, data):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM jobs WHERE name=?',(data['name'],)).fetchone()
            if not row or row['status']!='lokal' or not secrets.compare_digest(row['fehler'] or '',data['token']) or row['basis']!=data['basis']:
                raise ValueError('Lokaler Auftrag wurde inzwischen geändert.')
            if data.get('aktion')=='fortschritt':
                db.execute('UPDATE jobs SET fortschritt=?,versuch_ab=? WHERE name=?',(max(0,min(99,int(data['fortschritt']))),time.time()+21600,data['name']))
                return
            result=data['ergebnis']
            dauer=float(result['duration'])
            if self.basis(row['datei'])!=row['basis']:
                raise ValueError('Audiodatei wurde inzwischen geändert.')
            erwartet=row['dauer']
            if not isinstance(erwartet,(int,float)) or not math.isfinite(erwartet) or erwartet<=0:
                # Beim Einreihen unbekannte Dauer (0) ist kein Sollwert: serverseitig messen.
                erwartet=self.dauer_proben(row['datei'])
            if not math.isfinite(dauer) or dauer<=0 or abs(dauer-erwartet)>max(3,erwartet*.01):
                raise ValueError('Ergebnis passt nicht zur Audiodauer.')
            segments=[]
            for s in result.get('segments') or []:
                try:
                    a,b=float(s['start']),float(s['end'])
                    gueltig=isinstance(s.get('text'),str) and 0<=a<b<=dauer+.1
                except (AttributeError,KeyError,TypeError,ValueError):
                    gueltig=False
                if not gueltig:
                    raise ValueError('Ungültiges lokales Segment.')
                segments.append({**s,'start':a,'end':b})
            result={**result,'segments':segments,'words':gueltige_woerter(result.get('words') or [],dauer)}
            db.execute("UPDATE jobs SET status='bereit',fortschritt=100,daten=?,fehler=NULL,dauer=? WHERE name=?",(json.dumps(result,ensure_ascii=False),erwartet,data['name']))
            db.execute('DELETE FROM teile WHERE name=?',(data['name'],))

    def lesen(self, name, datei):
        with self.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE name=?',(name,)).fetchone()
        if not row or row['basis'] != self.basis(datei):
            return {'status':'fehlt'}
        return {'status':row['status'],'fortschritt':row['fortschritt'], 'error':row['fehler'] if row['status']!='lokal' else None,
                'geschuetzt':bool(row['geschuetzt']), 'daten':json.loads(row['daten']) if row['daten'] else None}

    def aktive_segmente(self, name, datei, original, korrekturen):
        """Aktivierte Fassung einfrieren, sobald darauf Textkorrekturen entstehen."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM jobs WHERE name=?',(name,)).fetchone()
            if not row or row['basis'] != self.basis(datei) or row['status'] != 'bereit':
                return original
            if row['aktiv']:
                return json.loads(row['aktiv'])
            segments = original if korrekturen else json.loads(row['daten'])['segments']
            db.execute('UPDATE jobs SET aktiv=?,geschuetzt=? WHERE name=?',
                       (json.dumps(segments,ensure_ascii=False),bool(korrekturen),name))
            return segments

    def zustand(self, name, status, fortschritt=None, fehler=None, job=None, versuch_ab=None):
        # Mit job nur den beanspruchten Auftrag (gleiche basis und Versuchs-ID) ändern,
        # nie einen inzwischen per einreihen() ersetzten oder neu vergebenen.
        sql="UPDATE jobs SET status=?,fortschritt=COALESCE(?,fortschritt),fehler=?,versuch_ab=COALESCE(?,versuch_ab) WHERE name=? AND status NOT IN ('lokal','bereit')"
        werte=[status,fortschritt,fehler,versuch_ab,name]
        if job is not None:
            sql+=' AND basis=? AND versuch IS ?'
            werte+=[job['basis'],job.get('versuch')]
        with self.db() as db:
            if not db.execute(sql,werte).rowcount:
                raise Uebernommen()

    @staticmethod
    def _gehoert(db, job):
        return db.execute("SELECT 1 FROM jobs WHERE name=? AND basis=? AND versuch IS ? AND status='laeuft'",
                          (job['name'],job['basis'],job.get('versuch'))).fetchone() is not None

    def arbeiten(self):
        while True:
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                self._abgelaufene_freigeben(db)
                row = db.execute("SELECT * FROM jobs WHERE status='wartet' OR (status='fehler' AND versuch_ab<?) ORDER BY dauer,name LIMIT 1",(time.time(),)).fetchone()
                if row:
                    row={**dict(row),'status':'laeuft','versuch':secrets.token_hex(12)}
                    db.execute("UPDATE jobs SET status='laeuft',versuch=? WHERE name=?",(row['versuch'],row['name']))
            if not row:
                self.wakeup.wait(15);self.wakeup.clear();continue
            try:
                self.verarbeiten(row)
            except Uebernommen:
                continue
            except Exception as exc:
                try:
                    self.zustand(row['name'],'fehler',fehler=str(exc) if isinstance(exc,ValueError) else 'Neutranskription unterbrochen. Automatischer Wiederholungsversuch folgt.',
                                 job=row,versuch_ab=time.time()+3600)
                except Uebernommen:
                    continue

    def verarbeiten(self, job):
        name,datei,basis = job['name'],job['datei'],job['basis']
        self.zustand(name,'laeuft',0,job=job)
        dauer=self.dauer_proben(datei)
        words,segments=[],[]
        for start in range(0,math.ceil(dauer),240):
            ab,bis=max(0,start-1),min(dauer,start+241)
            with self.db() as db:
                old=db.execute('SELECT daten FROM teile WHERE name=? AND basis=? AND start=?',(name,basis,start)).fetchone()
            if old:
                data=json.loads(old[0])
            else:
                wav=subprocess.run([ffmpeg(),'-nostdin','-v','error','-ss',str(ab),'-i',datei,'-t',str(bis-ab),
                    '-af',filterkette(),'-ac','1','-ar','16000','-threads','1','-f','wav','pipe:1'],capture_output=True,check=True,timeout=300).stdout
                def warten(delay):
                    self.zustand(name,'kontingent',fehler=f'Spracherkennungskontingent erreicht. Automatischer Versuch in {math.ceil(delay/60)} Minuten.',job=job)
                data=Wortzeiten.transkribieren(wav,on_retry=warten)
                self.zustand(name,'laeuft',job=job)
                with self.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if not self._gehoert(db,job):
                        raise Uebernommen()
                    db.execute('INSERT OR REPLACE INTO teile VALUES (?,?,?,?)',(name,basis,start,json.dumps(data)))
            kandidaten=[{**w,'start':round(w['start']+ab,3),'end':round(w['end']+ab,3)} for w in gueltige_woerter(data.get('words') or [],bis-ab)]
            words.extend(naht_woerter(words,kandidaten,start,min(start+240,dauer)))
            for s in data.get('segments') or []:
                if s.get('no_speech_prob',0)>.85 and s.get('avg_logprob',0)<-.6:
                    continue
                a,b=float(s['start'])+ab,float(s['end'])+ab
                if start <= (a+b)/2 < min(start+240,dauer) and s.get('text','').strip():
                    segments.append({'start':max(0,round(a,3)),'end':min(dauer,round(b,3)),'text':s['text'].strip()})
            self.zustand(name,'laeuft',min(99,round(100*bis/dauer)),job=job)
        if self.basis(datei)!=basis:
            raise ValueError('Audiodatei wurde inzwischen verändert.')
        result={'segments':segments,'words':gueltige_woerter(words,dauer),'duration':dauer,
                'rezept':REZEPT,'erstellt':time.strftime('%Y-%m-%dT%H:%M:%S')}
        with self.db() as db:
            changed=db.execute("UPDATE jobs SET status='bereit',fortschritt=100,daten=?,fehler=NULL WHERE name=? AND basis=? AND versuch IS ? AND status='laeuft'",
                               (json.dumps(result,ensure_ascii=False),name,basis,job.get('versuch')))
            if not changed.rowcount:
                raise Uebernommen()
            db.execute('DELETE FROM teile WHERE name=?',(name,))
