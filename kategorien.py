"""Aufnahmen nach Ort und Uhrzeit einer Kategorie zuordnen (z.B. "Therapie").

Der Handy-Standort kommt aus Home Assistant (device_tracker/person mit GPS).
Home Assistant hebt den Verlauf nur einige Tage auf; deshalb speichert Keepsaid
die Positionen dauerhaft selbst in `kategorien.sqlite3`. Regeln gelten rückwirkend
für alle Aufnahmen: Zeitregeln sofort, Ortsregeln soweit Positionen vorliegen.
Eine manuell gewählte Kategorie hat immer Vorrang.
"""
import bisect
import datetime
import json
import math
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

from keepsaid_config import env

# Eine Position gilt so lange, bis eine neue kommt; das iPhone meldet nur bei Bewegung.
MAX_ALTER = 12 * 3600
# Position etwas nach dem Start nehmen, falls die Aufnahme beim Ankommen begann.
VERSATZ_MAX = 300
WOCHENTAGE = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So']


def _zeitzone():
    name = env('ZEITZONE', 'Europe/Berlin')
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def _berlin_offset(utc):
    """Ersatz ohne tzdata: MEZ/MESZ (letzter Sonntag März/Oktober, 01:00 UTC)."""
    def letzter_sonntag(jahr, monat):
        d = datetime.datetime(jahr, monat, 31 if monat in (3, 10) else 30)
        return d - datetime.timedelta(days=(d.weekday() + 1) % 7)
    beginn = letzter_sonntag(utc.year, 3).replace(hour=1)
    ende = letzter_sonntag(utc.year, 10).replace(hour=1)
    return 2 if beginn <= utc < ende else 1


def lokal_zu_epoch(lokal):
    """Naive Ortszeit (wie `recorded_at`) in Unix-Sekunden umrechnen."""
    tz = _zeitzone()
    if tz is not None:
        return lokal.replace(tzinfo=tz).timestamp()
    roh = lokal.replace(tzinfo=datetime.timezone.utc).timestamp()
    # Offset an der ungefähren UTC-Zeit bestimmen; an den Umstellungsstunden genügt das.
    offset = _berlin_offset(datetime.datetime.utcfromtimestamp(roh - 3600))
    return roh - offset * 3600


def startzeit(eintrag):
    """Aufnahmebeginn als naive Ortszeit, aus Metadaten oder Dateinamen."""
    wert = eintrag.get('aufgenommen')
    if wert:
        try:
            d = datetime.datetime.fromisoformat(str(wert).replace('Z', '+00:00'))
            if d.tzinfo is not None:
                tz = _zeitzone()
                d = d.astimezone(tz).replace(tzinfo=None) if tz else d.replace(tzinfo=None)
            return d
        except ValueError:
            pass
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})?', eintrag.get('name') or '')
    if m:
        try:
            return datetime.datetime(*(int(x) for x in m.groups(default='0')))
        except ValueError:
            return None
    return None


def entfernung(lat1, lon1, lat2, lon2):
    """Haversine-Abstand in Metern."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _uhrzeit(text):
    if text in (None, ''):
        return None
    m = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*', str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError('Uhrzeit bitte als HH:MM angeben.')
    return f'{int(m.group(1)):02d}:{m.group(2)}'


class HomeAssistant:
    def __init__(self, url=None, token=None, entity=None):
        self.url = (url or env('HA_URL', '') or '').rstrip('/')
        self.token = token or env('HA_TOKEN', '') or ''
        self.entity = entity or env('HA_ENTITY', '') or ''

    @property
    def konfiguriert(self):
        return bool(self.url and self.token)

    def _get(self, pfad, params=None, timeout=30):
        url = self.url + pfad + ('?' + urllib.parse.urlencode(params) if params else '')
        req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + self.token})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def entitaet(self):
        """Konfigurierte Entität, sonst der erste GPS-Tracker, sonst die erste Person."""
        if self.entity:
            return self.entity
        states = self._get('/api/states')
        mit_gps = [s for s in states if 'latitude' in (s.get('attributes') or {})]
        for praefix, bedingung in (('device_tracker.', lambda s: s['attributes'].get('source_type') == 'gps'),
                                   ('person.', lambda s: True)):
            for s in mit_gps:
                if s['entity_id'].startswith(praefix) and bedingung(s):
                    self.entity = s['entity_id']
                    return self.entity
        raise ValueError('In Home Assistant wurde kein Gerät mit GPS-Standort gefunden.')

    @staticmethod
    def _punkt(state):
        a = state.get('attributes') or {}
        lat, lon = a.get('latitude'), a.get('longitude')
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return None
        zeit = state.get('last_updated') or state.get('last_changed')
        try:
            epoch = datetime.datetime.fromisoformat(zeit.replace('Z', '+00:00')).timestamp()
        except (AttributeError, ValueError):
            return None
        genau = a.get('gps_accuracy')
        return (epoch, float(lat), float(lon), float(genau) if isinstance(genau, (int, float)) else None)

    def verlauf(self, seit_epoch):
        beginn = datetime.datetime.fromtimestamp(seit_epoch, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        daten = self._get('/api/history/period/' + beginn, {
            'filter_entity_id': self.entitaet(),
            'significant_changes_only': '0',
            'end_time': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        }, timeout=60)
        return [p for reihe in daten for p in map(self._punkt, reihe) if p]

    def berechtigung(self):
        """Standortfreigabe der Companion-App ("Authorized Always" nötig für Hintergrund-Updates)."""
        entitaet = self.entitaet()
        if not entitaet.startswith('device_tracker.'):
            return None
        try:
            return self._get('/api/states/sensor.' + entitaet.split('.', 1)[1] + '_location_permission').get('state')
        except Exception:
            return None

    def jetzt(self):
        punkt = self._punkt(self._get('/api/states/' + urllib.parse.quote(self.entitaet())))
        if not punkt:
            raise ValueError('Home Assistant liefert gerade keinen GPS-Standort.')
        return punkt


class Kategorien:
    def __init__(self, pfad, ha=None):
        self.pfad = Path(pfad)
        self.ha = ha if ha is not None else HomeAssistant()
        self.lock = threading.Lock()
        self._punkte = None
        self.sync_fehler = None
        self.letzter_sync = None
        self.berechtigung = None
        with closing(sqlite3.connect(self.pfad)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS regeln (
                id INTEGER PRIMARY KEY, kategorie TEXT NOT NULL, ortname TEXT,
                lat REAL, lon REAL, radius REAL, wochentage TEXT, von TEXT, bis TEXT)''')
            db.execute('CREATE TABLE IF NOT EXISTS zuordnung (aufnahme TEXT PRIMARY KEY, kategorie TEXT NOT NULL, gesetzt REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS standorte (zeit REAL PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL, genauigkeit REAL)')

    def _db(self):
        db = sqlite3.connect(self.pfad, timeout=10)
        db.row_factory = sqlite3.Row
        return closing(db)

    # --- Standorte -----------------------------------------------------------------

    def punkte_speichern(self, punkte):
        with self._db() as db, db:
            db.executemany('INSERT OR IGNORE INTO standorte VALUES (?,?,?,?)', punkte)
        self._punkte = None

    def _alle_punkte(self):
        if self._punkte is None:
            with self._db() as db:
                rows = db.execute('SELECT zeit,lat,lon,genauigkeit FROM standorte ORDER BY zeit').fetchall()
            self._punkte = ([r[0] for r in rows], [tuple(r) for r in rows])
        return self._punkte

    def standort_bei(self, epoch):
        zeiten, punkte = self._alle_punkte()
        i = bisect.bisect_right(zeiten, epoch) - 1
        if i < 0 or epoch - zeiten[i] > MAX_ALTER:
            return None
        zeit, lat, lon, genau = punkte[i]
        return {'lat': lat, 'lon': lon, 'genauigkeit': genau, 'alter_min': round((epoch - zeit) / 60)}

    def ha_sync(self):
        """Neue Positionen aus Home Assistant übernehmen (seit dem letzten Punkt, höchstens 30 Tage)."""
        if not self.ha.konfiguriert:
            return 0
        with self.lock:
            zeiten, _ = self._alle_punkte()
            seit = max(zeiten[-1] if zeiten else 0, time.time() - 30 * 86400)
            try:
                punkte = self.ha.verlauf(seit)
            except Exception as e:
                self.sync_fehler = str(e) or e.__class__.__name__
                raise
            self.punkte_speichern(punkte)
            self.berechtigung = self.ha.berechtigung()
            self.sync_fehler = None
            self.letzter_sync = time.time()
            return len(punkte)

    def sync_schleife(self, intervall=900):
        while True:
            try:
                self.ha_sync()
            except Exception:
                pass  # Fehler steht in sync_fehler und erscheint in der Oberfläche.
            time.sleep(intervall)

    def jetzt(self):
        punkt = self.ha.jetzt()
        self.punkte_speichern([punkt])
        return {'lat': punkt[1], 'lon': punkt[2], 'genauigkeit': punkt[3]}

    # --- Regeln --------------------------------------------------------------------

    def regeln(self):
        with self._db() as db:
            rows = db.execute('SELECT * FROM regeln ORDER BY kategorie COLLATE NOCASE, id').fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['wochentage'] = [int(x) for x in (d['wochentage'] or '').split(',') if x != '']
            out.append(d)
        return out

    def regel_speichern(self, d):
        kategorie = str(d.get('kategorie') or '').strip()
        if not kategorie or len(kategorie) > 80:
            raise ValueError('Bitte eine Kategorie (höchstens 80 Zeichen) angeben.')
        lat, lon = d.get('lat'), d.get('lon')
        hat_ort = lat not in (None, '') and lon not in (None, '')
        if hat_ort:
            lat, lon = float(lat), float(lon)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError('Ungültige Koordinaten.')
            radius = float(d.get('radius') or 150)
            if not 10 <= radius <= 50000:
                raise ValueError('Radius bitte zwischen 10 m und 50 km.')
        else:
            lat = lon = radius = None
        tage = sorted({int(x) for x in d.get('wochentage') or [] if 0 <= int(x) <= 6})
        von, bis = _uhrzeit(d.get('von')), _uhrzeit(d.get('bis'))
        if (von is None) != (bis is None):
            raise ValueError('Für ein Zeitfenster bitte Beginn und Ende angeben.')
        if not hat_ort and not tage and not von:
            raise ValueError('Eine Regel braucht einen Ort, Wochentage oder ein Zeitfenster.')
        werte = (kategorie, str(d.get('ortname') or '').strip()[:80] or None, lat, lon, radius,
                 ','.join(map(str, tage)), von, bis)
        with self._db() as db, db:
            if d.get('id'):
                cur = db.execute('UPDATE regeln SET kategorie=?,ortname=?,lat=?,lon=?,radius=?,wochentage=?,von=?,bis=? WHERE id=?',
                                 (*werte, int(d['id'])))
                if not cur.rowcount:
                    raise ValueError('Regel nicht gefunden.')
            else:
                db.execute('INSERT INTO regeln (kategorie,ortname,lat,lon,radius,wochentage,von,bis) VALUES (?,?,?,?,?,?,?,?)', werte)

    def regel_loeschen(self, regel_id):
        with self._db() as db, db:
            db.execute('DELETE FROM regeln WHERE id=?', (int(regel_id),))

    # --- Zuordnung -----------------------------------------------------------------

    def manuell(self):
        with self._db() as db:
            return {r[0]: r[1] for r in db.execute('SELECT aufnahme,kategorie FROM zuordnung')}

    def setzen(self, aufnahme, kategorie):
        """Kategorie fest setzen. None = zurück zur Automatik, '' = bewusst keine Kategorie."""
        with self._db() as db, db:
            if kategorie is None:
                db.execute('DELETE FROM zuordnung WHERE aufnahme=?', (aufnahme,))
            else:
                kategorie = str(kategorie).strip()
                if len(kategorie) > 80:
                    raise ValueError('Kategorie ist zu lang.')
                db.execute('INSERT OR REPLACE INTO zuordnung VALUES (?,?,?)', (aufnahme, kategorie, time.time()))

    @staticmethod
    def _passt(regel, start, ort):
        if regel['wochentage'] and start.weekday() not in regel['wochentage']:
            return None
        if regel['von']:
            hm = start.strftime('%H:%M')
            von, bis = regel['von'], regel['bis']
            if not (von <= hm <= bis if von <= bis else hm >= von or hm <= bis):
                return None
        if regel['lat'] is not None:
            if not ort:
                return None
            abstand = entfernung(ort['lat'], ort['lon'], regel['lat'], regel['lon'])
            # Ungenaue Fixes etwas großzügiger behandeln, aber höchstens 100 m.
            if abstand > regel['radius'] + min(ort.get('genauigkeit') or 0, 100):
                return None
            return (2 if regel['von'] or regel['wochentage'] else 1, -regel['radius'])
        return (0, 0)

    def bewerten(self, eintrag, regeln, manuell):
        """Kategorie, Herkunft und Ort für eine Aufnahme aus der Liste bestimmen."""
        start = startzeit(eintrag)
        ort = None
        if start:
            versatz = min((eintrag.get('dauer') or 0) / 2, VERSATZ_MAX)
            ort = self.standort_bei(lokal_zu_epoch(start) + versatz)
        info = {'kategorie': None, 'kategorie_quelle': None, 'ort': ort}
        name = eintrag['name']
        if name in manuell:
            info.update(kategorie=manuell[name] or None, kategorie_quelle='manuell')
            return info
        if not start:
            return info
        beste = None
        for regel in regeln:
            rang = self._passt(regel, start, ort)
            if rang is not None and (beste is None or rang > beste[0]):
                beste = (rang, regel)
        if beste:
            regel = beste[1]
            info.update(kategorie=regel['kategorie'], kategorie_quelle='ort' if regel['lat'] is not None else 'zeit',
                        regel_id=regel['id'], ortname=regel['ortname'])
        return info

    def beschriften(self, eintraege):
        regeln, manuell = self.regeln(), self.manuell()
        return [{**e, **self.bewerten(e, regeln, manuell)} for e in eintraege]

    def uebersicht(self, eintraege):
        beschriftet = self.beschriften(eintraege)
        regeln = self.regeln()
        treffer = {}
        for e in beschriftet:
            if e.get('regel_id'):
                treffer[e['regel_id']] = treffer.get(e['regel_id'], 0) + 1
        for r in regeln:
            r['treffer'] = treffer.get(r['id'], 0)
        zeiten, _ = self._alle_punkte()
        kategorien = sorted({e['kategorie'] for e in beschriftet if e.get('kategorie')} | {r['kategorie'] for r in regeln},
                            key=str.casefold)
        return {
            'regeln': regeln,
            'kategorien': kategorien,
            'zaehlung': {k: sum(1 for e in beschriftet if e.get('kategorie') == k) for k in kategorien},
            'ha': {
                'konfiguriert': self.ha.konfiguriert,
                'entitaet': self.ha.entity or None,
                'punkte': len(zeiten),
                'aeltester': zeiten[0] if zeiten else None,
                'neuester': zeiten[-1] if zeiten else None,
                'letzter_sync': self.letzter_sync,
                'fehler': self.sync_fehler,
                'berechtigung': self.berechtigung,
                'nur_im_vordergrund': bool(self.berechtigung) and 'always' not in self.berechtigung.lower(),
            },
        }
