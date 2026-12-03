"""Separate, durable MossFormer2/Groq/MacBook runs and raw (non-MossFormer) re-transcription."""
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from asr_abschnitte import abschnitt
from titel import lade_env
from wortzeiten import Wortzeiten, gueltige_woerter

REZEPT = 'mossformer2-48k-clearvoice012-context3-core60-v1'
ROH_REZEPT = 'ohne-mossformer-raw-v1'
ANBIETER = ('filter', 'groq', 'macbook')
ROH_ANBIETER = 'ohne_moss_macbook'


class MossLaeufe:
    def __init__(self, pfad):
        self.pfad = Path(pfad)
        self.audio = self.pfad.parent / 'mossformer'
        self.audio.mkdir(exist_ok=True)
        self._roh_wakeup = threading.Event()
        self._roh_lock = threading.Lock()
        self._roh_thread = None
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('''CREATE TABLE IF NOT EXISTS runs (
                name TEXT, basis TEXT, anbieter TEXT, dauer REAL, status TEXT DEFAULT 'wartet',
                fortschritt INTEGER DEFAULT 0, daten TEXT, fehler TEXT, retry REAL DEFAULT 0,
                PRIMARY KEY(name,basis,anbieter))''')
            db.execute('CREATE TABLE IF NOT EXISTS aktiv (name TEXT PRIMARY KEY, basis TEXT, daten TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS deaktiviert (
                name TEXT PRIMARY KEY, aktualisiert TEXT DEFAULT CURRENT_TIMESTAMP)''')
            db.execute('''CREATE TABLE IF NOT EXISTS roh_runs (
                name TEXT, basis TEXT, datei TEXT, dauer REAL, status TEXT DEFAULT 'wartet',
                fortschritt INTEGER DEFAULT 0, daten TEXT, fehler TEXT, anbieter TEXT DEFAULT 'groq',
                retry REAL DEFAULT 0, PRIMARY KEY(name,basis))''')
            db.execute('''CREATE TABLE IF NOT EXISTS roh_teile (
                name TEXT, basis TEXT, start INTEGER, daten TEXT,
                PRIMARY KEY(name,basis,start))''')
            db.execute('CREATE TABLE IF NOT EXISTS roh_aktiv (name TEXT PRIMARY KEY, basis TEXT, daten TEXT)')
            db.execute("UPDATE roh_runs SET status='wartet' WHERE status='laeuft'")

    @contextmanager
    def db(self):
        """Transaktion wie `with sqlite3.connect()`, schließt die Verbindung danach aber sicher."""
        db = sqlite3.connect(self.pfad, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def basis(datei):
        return hashlib.sha256((Wortzeiten.basis(datei) + REZEPT).encode()).hexdigest()

    @staticmethod
    def roh_basis(datei):
        return hashlib.sha256((Wortzeiten.basis(datei) + ROH_REZEPT).encode()).hexdigest()

    @staticmethod
    def dateidauer(datei):
        try:
            dauer=float(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration',
                '-of','csv=p=0',str(datei)],timeout=30,stderr=subprocess.DEVNULL))
        except (OSError,ValueError,subprocess.SubprocessError):
            return None
        return dauer if math.isfinite(dauer) and dauer>0 else None

    def moss_deaktiviert(self, name):
        with self.db() as db:
            return db.execute('SELECT 1 FROM deaktiviert WHERE name=?', (name,)).fetchone() is not None

    def alle_deaktiviert(self):
        with self.db() as db:
            return {r[0] for r in db.execute('SELECT name FROM deaktiviert')}

    def setze_moss_aktiv(self, name, aktiv):
        with self.db() as db:
            if aktiv:
                db.execute('DELETE FROM deaktiviert WHERE name=?', (name,))
            else:
                db.execute(
                    'INSERT INTO deaktiviert (name) VALUES (?) '
                    'ON CONFLICT(name) DO UPDATE SET aktualisiert=CURRENT_TIMESTAMP',
                    (name,),
                )
        return not aktiv

    def einreihen(self, name, datei, dauer):
        basis = self.basis(datei)
        with self.db() as db:
            for anbieter in ANBIETER:
                db.execute('INSERT OR IGNORE INTO runs(name,basis,anbieter,dauer) VALUES (?,?,?,?)',
                           (name, basis, anbieter, dauer))

    def roh_einreihen(self, name, datei, dauer=None, erzwingen=False, starten=True):
        """Reiht eine Neutranskription direkt aus dem Original-Audio (ohne MossFormer2) ein."""
        datei = Path(datei)
        basis = self.roh_basis(datei)
        if not dauer:
            dauer = self.dateidauer(datei) or 0
        with self.db() as db:
            row = db.execute('SELECT status, fortschritt, fehler, anbieter FROM roh_runs WHERE name=? AND basis=?',
                             (name, basis)).fetchone()
            if row and not erzwingen and row['status'] in ('wartet', 'laeuft', 'bereit'):
                state = {'status': row['status'], 'fortschritt': row['fortschritt'],
                         'error': row['fehler'], 'anbieter': row['anbieter']}
            else:
                db.execute(
                    'INSERT OR REPLACE INTO roh_runs(name,basis,datei,dauer,status,fortschritt,daten,fehler,anbieter,retry) '
                    'VALUES (?,?,?,?,?,?,?,?,?,0)',
                    (name, basis, str(datei), dauer, 'wartet', 0, None, '', 'groq'),
                )
                if erzwingen:
                    db.execute('DELETE FROM roh_teile WHERE name=? AND basis=?', (name, basis))
                    db.execute('DELETE FROM roh_aktiv WHERE name=?', (name,))
                state = {'status': 'wartet', 'fortschritt': 0, 'error': '', 'anbieter': 'groq'}
        if starten:
            self.roh_starten()
        self._roh_wakeup.set()
        return state

    def roh_starten(self):
        lade_env()
        if not os.environ.get('GROQ_API_KEY'):
            return
        with self._roh_lock:
            if self._roh_thread is None or not self._roh_thread.is_alive():
                self._roh_thread = threading.Thread(target=self._roh_arbeiten, daemon=True, name='ohne-moss-asr')
                self._roh_thread.start()

    def _roh_arbeiten(self):
        while True:
            lade_env()
            if not os.environ.get('GROQ_API_KEY'):
                return
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute(
                    "SELECT * FROM roh_runs WHERE (status='wartet' OR (status='fehler' AND retry<=?)) "
                    "AND datei IS NOT NULL ORDER BY dauer, name LIMIT 1",
                    (time.time(),),
                ).fetchone()
                if row:
                    db.execute("UPDATE roh_runs SET status='laeuft', fehler='' WHERE name=? AND basis=?",
                               (row['name'], row['basis']))
            if not row:
                self._roh_wakeup.wait(15)
                self._roh_wakeup.clear()
                continue
            try:
                self._roh_verarbeiten(dict(row))
            except Exception as exc:
                with self.db() as db:
                    db.execute(
                        "UPDATE roh_runs SET status='fehler', fehler=?, retry=? WHERE name=? AND basis=? AND status!='bereit'",
                        (str(exc)[:400], time.time() + 1800, row['name'], row['basis']),
                    )

    def _roh_verarbeiten(self, job):
        name, basis, datei = job['name'], job['basis'], job['datei']
        dauer = self.dateidauer(datei)
        if not dauer:
            raise ValueError('Original-Audiodatei konnte nicht gelesen werden.')
        segments, words = [], []
        for start in range(0, math.ceil(dauer), 240):
            ab, bis = max(0, start - 2), min(dauer, start + 242)
            with self.db() as db:
                old = db.execute(
                    'SELECT daten FROM roh_teile WHERE name=? AND basis=? AND start=?',
                    (name, basis, start),
                ).fetchone()
            if old:
                data = json.loads(old[0])
            else:
                wav = subprocess.run(
                    ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(ab), '-i', str(datei),
                     '-t', str(bis - ab), '-ac', '1', '-ar', '16000', '-threads', '1',
                     '-f', 'wav', 'pipe:1'],
                    capture_output=True, check=True, timeout=300,
                ).stdout
                data = Wortzeiten.transkribieren(wav, attempts=2)
                with self.db() as db:
                    db.execute('INSERT OR REPLACE INTO roh_teile VALUES (?,?,?,?)',
                               (name, basis, start, json.dumps(data)))
            accepted, w = abschnitt(data, ab, start, min(start + 240, dauer), dauer, bisher=words)
            words.extend(w)
            segments.extend(accepted)
            with self.db() as db:
                db.execute(
                    "UPDATE roh_runs SET status='laeuft', fortschritt=?, anbieter='groq' WHERE name=? AND basis=? AND status!='bereit'",
                    (min(99, round(100 * bis / dauer)), name, basis),
                )
        if self.roh_basis(datei) != basis:
            raise ValueError('Audiodatei wurde inzwischen geändert.')
        result = {
            'segments': segments,
            'words': gueltige_woerter(words, dauer),
            'duration': dauer,
            'rezept': ROH_REZEPT,
            'anbieter': 'ohne_moss_groq',
            'modell': 'whisper-large-v3',
            'erstellt': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        with self.db() as db:
            db.execute(
                "UPDATE roh_runs SET status='bereit', fortschritt=100, daten=?, fehler='', anbieter='groq', dauer=? "
                "WHERE name=? AND basis=?",
                (json.dumps(result, ensure_ascii=False), dauer, name, basis),
            )
            db.execute('DELETE FROM roh_teile WHERE name=?', (name,))

    def roh_lesen(self, name, datei):
        with self.db() as db:
            row = db.execute('SELECT * FROM roh_runs WHERE name=? AND basis=?',
                             (name, self.roh_basis(datei))).fetchone()
        if not row:
            return {'status': 'fehlt', 'fortschritt': 0, 'error': '', 'daten': None}
        return {
            'status': row['status'],
            'fortschritt': row['fortschritt'],
            'error': row['fehler'] or '',
            'anbieter': row['anbieter'],
            'daten': json.loads(row['daten']) if row['daten'] else None,
        }

    def roh_aktive_fassung(self, name, datei, korrekturen, roh=None):
        basis = self.roh_basis(datei)
        roh = roh if roh is not None else self.roh_lesen(name, datei)
        with self.db() as db:
            row = db.execute('SELECT * FROM roh_aktiv WHERE name=? AND basis=?', (name, basis)).fetchone()
            if korrekturen:
                return json.loads(row['daten']) if row else None
            result = roh.get('daten') if roh.get('status') == 'bereit' else None
            if result:
                encoded = json.dumps(result, ensure_ascii=False)
                if not row or row['daten'] != encoded:
                    db.execute('INSERT OR REPLACE INTO roh_aktiv VALUES (?,?,?)', (name, basis, encoded))
            return result

    def jobs(self, aufnahmen, pfad):
        result = []
        deaktiviert = self.alle_deaktiviert()
        for r in aufnahmen:
            try:
                datei = pfad(r['name'])
            except (OSError, ValueError):
                continue
            if r['name'] in deaktiviert:
                rbasis = self.roh_basis(datei)
                with self.db() as db:
                    rrow = db.execute('SELECT * FROM roh_runs WHERE name=? AND basis=?', (r['name'], rbasis)).fetchone()
                if rrow and rrow['status'] != 'bereit' and rrow['retry'] <= time.time():
                    result.append({'name': r['name'], 'basis': rbasis, 'datei': datei.name,
                                   'dauer': rrow['dauer'] or r.get('dauer') or 0, 'anbieter': ROH_ANBIETER})
                continue
            self.einreihen(r['name'], datei, r.get('dauer') or 0)
            basis = self.basis(datei)
            with self.db() as db:
                rows = db.execute('SELECT * FROM runs WHERE name=? AND basis=?', (r['name'], basis)).fetchall()
            for row in rows:
                if row['anbieter']!='filter' and not any(r['anbieter']=='filter' and r['status']=='bereit' for r in rows):
                    continue
                if row['status'] != 'bereit' and row['retry'] <= time.time():
                    result.append({'name':r['name'], 'basis':basis, 'datei':datei.name,
                                   'dauer':row['dauer'], 'anbieter':row['anbieter']})
        # Finish each short recording, while cloud backoff never prevents local processing.
        order = (*ANBIETER, ROH_ANBIETER)
        return sorted(result, key=lambda j:(j['dauer'], j['name'], order.index(j['anbieter'])))

    def lesen(self, name, datei, mit_daten=True):
        cols = 'anbieter, status, fortschritt, fehler, daten' if mit_daten else 'anbieter, status, fortschritt, fehler'
        with self.db() as db:
            rows = db.execute(f'SELECT {cols} FROM runs WHERE name=? AND basis=?', (name, self.basis(datei))).fetchall()
        return {r['anbieter']: {
            'status': r['status'],
            'fortschritt': r['fortschritt'],
            'error': r['fehler'],
            'daten': (json.loads(r['daten']) if mit_daten and r['daten'] else None),
        } for r in rows}

    def aktive_fassung(self, name, datei, korrekturen, runs=None):
        basis = self.basis(datei)
        with self.db() as db:
            row = db.execute('SELECT daten FROM aktiv WHERE name=? AND basis=?', (name, basis)).fetchone()
            if korrekturen:
                return json.loads(row['daten']) if row else None
            result = None
            if runs is not None:
                result = next((runs[p]['daten'] for p in ('groq', 'macbook')
                               if runs.get(p, {}).get('status') == 'bereit' and runs[p].get('daten') is not None), None)
            if result is None:
                for p in ('groq', 'macbook'):
                    r = db.execute(
                        "SELECT daten FROM runs WHERE name=? AND basis=? AND anbieter=? AND status='bereit'",
                        (name, basis, p),
                    ).fetchone()
                    if r and r['daten']:
                        encoded = r['daten']
                        if not row or row['daten'] != encoded:
                            db.execute('INSERT OR REPLACE INTO aktiv VALUES (?,?,?)', (name, basis, encoded))
                        return json.loads(encoded)
                return None
            encoded = json.dumps(result, ensure_ascii=False)
            if not row or row['daten'] != encoded:
                db.execute('INSERT OR REPLACE INTO aktiv VALUES (?,?,?)', (name, basis, encoded))
            return result

    def alle_status_kurz(self):
        """Schnelle Sammelübersicht für das Dashboard (ein einziger DB-Aufruf)."""
        with self.db() as db:
            deaktiviert = {r[0] for r in db.execute('SELECT name FROM deaktiviert')}
            aktiv_namen = {r[0] for r in db.execute('SELECT name FROM aktiv')}
            roh_aktiv_namen = {r[0] for r in db.execute('SELECT name FROM roh_aktiv')}
            fertig_moss = {r[0] for r in db.execute("SELECT DISTINCT name FROM runs WHERE anbieter IN ('groq','macbook') AND status='bereit'")}
            fertig_roh = {r[0] for r in db.execute("SELECT DISTINCT name FROM roh_runs WHERE status='bereit'")}
        return {
            'deaktiviert': deaktiviert,
            'hat_moss': aktiv_namen | fertig_moss,
            'hat_roh': roh_aktiv_namen | fertig_roh,
        }

    def statistik(self):
        with self.db() as db:
            # Superseded source versions remain archived, but are not counted twice.
            rows = db.execute('SELECT anbieter,status,COUNT(*) n FROM runs WHERE rowid IN '
                '(SELECT MAX(rowid) FROM runs GROUP BY name,anbieter) GROUP BY anbieter,status').fetchall()
            roh_rows = db.execute('SELECT status,COUNT(*) n FROM roh_runs WHERE rowid IN '
                '(SELECT MAX(rowid) FROM roh_runs GROUP BY name) GROUP BY status').fetchall()
        out = {p:{'gesamt':0,'fertig':0,'laeuft':0,'fehler':0} for p in ANBIETER}
        for r in rows:
            d=out[r['anbieter']];d['gesamt']+=r['n']
            if r['status']=='bereit':d['fertig']+=r['n']
            elif r['status']=='laeuft':d['laeuft']+=r['n']
            elif r['status']=='fehler':d['fehler']+=r['n']
        roh_stat = {'gesamt':0,'fertig':0,'laeuft':0,'fehler':0}
        for r in roh_rows:
            roh_stat['gesamt'] += r['n']
            if r['status']=='bereit':roh_stat['fertig']+=r['n']
            elif r['status']=='laeuft':roh_stat['laeuft']+=r['n']
            elif r['status']=='fehler':roh_stat['fehler']+=r['n']
        if roh_stat['gesamt']:
            out['ohne_moss'] = roh_stat
        return out

    def _validiere_ergebnis(self, result, soll, erwartetes_rezept):
        if not isinstance(result, dict) or result.get('rezept') != erwartetes_rezept:
            raise ValueError('Falsches Filterrezept.')
        dauer = float(result['duration'])
        if not math.isfinite(dauer) or dauer <= 0 or abs(dauer - soll) > max(2, soll * .005):
            raise ValueError('Audiodauer passt nicht zum Auftrag.')
        segmente = []
        for s in result['segments']:
            # Geprüfte Zahlen speichern, nicht die Originale: Strings wie "1.5" würden
            # später beim Vergleich mit Sprecherzeiten in detail() scheitern.
            start, ende = (float(s['start']), float(s['end'])) if isinstance(s, dict) else (0, 0)
            if not isinstance(s, dict) or not isinstance(s.get('text'), str) or not 0 <= start < ende <= dauer + .05:
                raise ValueError('Ungültiges Transkriptsegment.')
            segmente.append({**s, 'start': start, 'end': ende})
        return {**result, 'segments': segmente, 'words': gueltige_woerter(result.get('words') or [], dauer)}, dauer

    def speichern(self, data, datei):
        name,basis,anbieter=data['name'],data['basis'],data['anbieter']
        state=data['status']
        if state not in ('bereit','laeuft','fehler'):
            raise ValueError('Ungültiger Auftragsstatus.')
        result=data.get('ergebnis')
        if anbieter == ROH_ANBIETER:
            if basis != self.roh_basis(datei):
                raise ValueError('Auftrag passt nicht mehr zur Aufnahme.')
            if state == 'bereit':
                with self.db() as db:
                    row = db.execute('SELECT dauer FROM roh_runs WHERE name=? AND basis=?', (name, basis)).fetchone()
                soll = (self.dateidauer(datei) or (row['dauer'] if row else 0)) if row else 0
                if not row:
                    raise ValueError('Audiodauer passt nicht zum Auftrag.')
                result, _ = self._validiere_ergebnis(result, soll, ROH_REZEPT)
            with self.db() as db:
                changed = db.execute(
                    '''UPDATE roh_runs SET status=?,fortschritt=?,daten=COALESCE(?,daten),fehler=?,anbieter='macbook',retry=?
                    WHERE name=? AND basis=?''',
                    (state, 100 if state == 'bereit' else max(0, min(99, int(data.get('fortschritt', 0)))),
                     json.dumps(result, ensure_ascii=False) if result else None,
                     str(data.get('error') or '')[:400], time.time() + min(86400, max(0, float(data.get('retry', 0)))),
                     name, basis),
                )
                if not changed.rowcount:
                    raise ValueError('Auftrag fehlt.')
            return
        if anbieter not in ANBIETER or basis != self.basis(datei):
            raise ValueError('Auftrag passt nicht mehr zur Aufnahme.')
        if state=='bereit':
            if anbieter=='filter':
                for suffix in ('.flac','.mp3'):
                    if not (self.audio/(basis+suffix)).is_file():
                        raise ValueError('Bereinigte Audiodatei fehlt.')
            else:
                with self.db() as db:
                    row=db.execute('SELECT dauer FROM runs WHERE name=? AND basis=? AND anbieter=?',
                                   (name,basis,anbieter)).fetchone()
                # Soundcore metadata can overstate the length; the stored audio file is authoritative.
                soll=(self.dateidauer(datei) or row['dauer']) if row else 0
                if not row:
                    raise ValueError('Audiodauer passt nicht zum Auftrag.')
                result, _ = self._validiere_ergebnis(result, soll, REZEPT)
        with self.db() as db:
            changed=db.execute('''UPDATE runs SET status=?,fortschritt=?,daten=COALESCE(?,daten),fehler=?,retry=?
                WHERE name=? AND basis=? AND anbieter=?''', (state,100 if state=='bereit' else
                max(0,min(99,int(data.get('fortschritt',0)))),json.dumps(result,ensure_ascii=False) if result else None,
                str(data.get('error') or '')[:400],time.time()+min(86400,max(0,float(data.get('retry',0)))),
                name,basis,anbieter))
            if not changed.rowcount:raise ValueError('Auftrag fehlt.')
