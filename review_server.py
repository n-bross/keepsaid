"""Lokale Sprecherprüfung: .venv/bin/python review_server.py"""
import argparse
import datetime
import gzip
import hashlib
import json
import mimetypes
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from keepsaid_config import env, DEFAULT_SHARE
from hoerfassungen import Hoerfassungen
from honcho_sync import HonchoSync
from kategorien import Kategorien
from import_ablage import ImportAblage, parse_multipart_stream, ENDUNGEN as IMPORT_ENDUNGEN
from neutransk import Neutranskription
from mosslaeufe import MossLaeufe
from transkript_bloecke import bloecke, text_verteilen

from wortzeiten import Wortzeiten, zuordnen, gueltige_woerter
from zusammenfassung import Zusammenfassungen
from lesefassung import Lesefassungen, quelle as lesequelle
from stimmen import Stimmen, Konflikt
from titel import Titel, brauchbarer_titel, lade_env, titel_aus_zusammenfassung
from aufteilung import BereichIndex, original_bereiche, signatur, anwenden, text_bereiche, zeitwert, mit_unbekannten_bereichen

BASIS = Path(__file__).resolve().parent
ENDUNGEN = {'.ogg', '.opus', '.m4a', '.mp3', '.wav', '.flac', '.aac', '.mp4'}


def _datei_sig(pfad):
    try:
        st = Path(pfad).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class Quelle:
    def __init__(self, share, lokal=None, extra=None):
        self.share = share.rstrip('/')
        self.lokal = Path(lokal).resolve() if lokal else None
        self.extra = Path(extra).resolve() if extra else None

    def lesen(self, ordner, datei):
        if Path(datei).name != datei or datei in {'.', '..'}:
            raise ValueError('Ungültiger Dateiname.')
        if self.extra:
            p = self.extra / ordner / datei
            if p.is_file():
                return p.read_bytes()
        if self.lokal:
            return (self.lokal / ordner / datei).read_bytes()
        url = self.share + '/' + ordner + '/' + urllib.parse.quote(datei, safe='')
        # Audiodateien können bei langen Aufnahmen deutlich größer sein als JSONs.
        timeout = 180 if ordner == 'audio' and Path(datei).suffix.lower() in ENDUNGEN else 30
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()

    def liste(self, ordner):
        namen = []
        if self.lokal:
            basis_ordner = self.lokal / ordner
            if basis_ordner.is_dir():
                namen = [p.name for p in basis_ordner.iterdir() if p.is_file()]
        else:
            with urllib.request.urlopen(self.share + '/' + ordner + '/?ls', timeout=30) as r:
                namen = [urllib.parse.unquote(f['href'].lstrip('/')) for f in json.load(r).get('files', [])]
        if self.extra:
            zusatz = self.extra / ordner
            if zusatz.is_dir():
                vorhanden = set(namen)
                for p in zusatz.iterdir():
                    if p.is_file() and p.name not in vorhanden:
                        namen.append(p.name)
        return namen

    @lru_cache(maxsize=4096)
    def json(self, ordner, datei):
        return json.loads(self.lesen(ordner, datei))


class Anwendung:
    def __init__(self, quelle, stimmen):
        self.quelle, self.stimmen = quelle, stimmen
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        # Koordiniert das Aktivieren neuer Fassungen mit Textkorrekturen: Eine Korrektur
        # wird gegen genau die Fassung geprüft und gespeichert, die beim Prüfen aktiv war.
        self.text_lock = threading.RLock()
        self.clip_lock = threading.Semaphore(4)
        self.index = None
        self._index_version = 0
        self._dashboard_cache = None
        self._triage_cache = {}
        self._detail_cache = {}
        self._volltext_cache = {}
        self._detail_lock = threading.Lock()
        self._html_cache = None
        self.text_undo = {}
        self.titel = Titel(stimmen.pfad.with_name("titel.sqlite3"))
        self.zusammenfassungen = Zusammenfassungen(stimmen.pfad.with_name("zusammenfassungen.sqlite3"))
        self.wortzeiten = Wortzeiten(stimmen.pfad.with_name("wortzeiten.sqlite3"))
        self.hoerfassungen = Hoerfassungen(stimmen.pfad.parent / "hoerfassungen")
        self.lesefassungen = Lesefassungen(stimmen.pfad.with_name("lesefassungen.sqlite3"))
        self.neu = Neutranskription(stimmen.pfad.with_name("neutranskription.sqlite3"))
        self.moss = MossLaeufe(stimmen.pfad.with_name("mosslaeufe.sqlite3"))
        self.honcho = HonchoSync(stimmen.pfad.with_name("honcho.sqlite3"))
        self.importe = ImportAblage(stimmen.pfad.parent / "importe")
        self.kategorien = Kategorien(stimmen.pfad.with_name("kategorien.sqlite3"))
        if self.quelle.extra is None:
            self.quelle.extra = self.importe.ordner

    def _dashboard_sig(self):
        return (
            self._index_version,
            self.stimmen._cache_sig(),
            _datei_sig(self.moss.pfad),
            _datei_sig(self.moss.pfad.with_name(self.moss.pfad.name + '-wal')),
            _datei_sig(self.neu.pfad),
            _datei_sig(self.titel.pfad),
        )

    def aufnahmen(self, neu=False):
        with self.lock:
            if self.index is None or neu:
                if neu:
                    self.quelle.json.cache_clear()
                profile = self.quelle.liste('stimmprofile')
                audio = self.quelle.liste('audio')
                texte = set(self.quelle.liste('transkripte'))
                audios = {Path(f).stem: f for f in audio if Path(f).suffix.lower() in ENDUNGEN}
                # Erst lokal aufbauen; ein fehlgeschlagener Neuaufbau lässt den alten Index gelten.
                index = {}
                metadaten = set(audio)
                titel_cache = self.titel.eintraege()
                for f in sorted(profile, reverse=True):
                    if not f.endswith('.stimmen.json'):
                        continue
                    name = f[:-len('.stimmen.json')]
                    text = next((f'{name}.{s}.json' for s in ['gruendlich', 'schnell']
                                 if f'{name}.{s}.json' in texte), None)
                    if not text:
                        continue
                    hat_audio = name in audios
                    if hat_audio or (name + '.json' in metadaten):
                        index[name] = {
                            'name': name,
                            'audio': audios.get(name),
                            'hat_audio': hat_audio,
                            'transkript': text,
                        }
                def beschriften(eintrag):
                    name = eintrag['name']
                    daten = {}
                    if name + '.json' in metadaten:
                        try:
                            daten = self.quelle.json('audio', name + '.json')
                        except (OSError, ValueError):
                            pass
                    titel, titel_quelle = self._titel_aufloesen(eintrag, daten=daten, titel_cache=titel_cache)
                    dauer = daten.get('audio_duration')  # Soundcore-Metadaten: Millisekunden.
                    dauer = dauer / 1000 if isinstance(dauer, (int, float)) and math.isfinite(dauer) and dauer > 0 else None
                    if dauer is None and eintrag.get('audio'):
                        lokale_datei = self._lokaler_audiopfad(eintrag['audio'])
                        if lokale_datei:
                            try:
                                dauer = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries',
                                    'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1',
                                    str(lokale_datei)], timeout=15, stderr=subprocess.DEVNULL))
                                if not math.isfinite(dauer) or dauer <= 0:
                                    dauer = None
                            except (OSError, ValueError, subprocess.SubprocessError):
                                dauer = None
                    eintrag.update(
                        titel=titel,
                        titel_quelle=titel_quelle,
                        aufgenommen=daten.get('recorded_at'),
                        dauer=dauer,
                        quelle=daten.get('source'),
                    )
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(beschriften, index.values()))
                self.index = index
                self._index_version += 1
                self._dashboard_cache = None
            # Neue Titel aus dem Worker/Import werden ohne erneuten Share-Abruf sichtbar.
            if any(e['titel'] == 'Noch kein KI-Titel' for e in self.index.values()):
                cache = self.titel.eintraege()
                for eintrag in self.index.values():
                    if eintrag['titel'] == 'Noch kein KI-Titel' and eintrag['name'] in cache:
                        info = cache[eintrag['name']]
                        eintrag['titel'] = info['titel']
                        eintrag['titel_quelle'] = info['quelle']
            return list(self.index.values())

    def _lokaler_audiopfad(self, datei):
        if not datei:
            return None
        imp = self.importe.ordner / 'audio' / datei
        if imp.is_file():
            return imp
        if self.quelle.lokal:
            p = self.quelle.lokal / 'audio' / datei
            if p.is_file():
                return p
        w = BASIS / 'work' / datei
        if w.is_file():
            return w
        return None

    def wortzeiten_automatisch(self):
        """Alle lokalen Aufnahmen einreihen; die Wortzeiten-Pool verarbeitet seriell."""
        if self.neu.statistik()['gesamt'] or not self.quelle.lokal or not os.environ.get('GROQ_API_KEY'):
            return
        for eintrag in self.aufnahmen():
            if not eintrag.get('hat_audio', True):
                continue
            try:
                text = self.quelle.json('transkripte', eintrag['transkript'])
                if any(gueltige_woerter(s.get('words') or []) for s in text.get('segments', [])):
                    continue
                self.wortzeiten.starten(eintrag['name'], self.audio_pfad(eintrag['name']))
            except (OSError, ValueError) as exc:
                print(f"Wortzeiten {eintrag['name']}: {exc}", flush=True)

    def audio_automatisch(self):
        if not self.quelle.lokal:
            return
        deaktiviert = self.moss.alle_deaktiviert()
        for eintrag in sorted(self.aufnahmen(), key=lambda r: r.get('dauer') or 0):
            if not eintrag.get('hat_audio', True):
                continue
            try:
                pfad = self.audio_pfad(eintrag['name'])
                self.hoerfassungen.anfordern(pfad, prioritaet=10)
                if eintrag['name'] not in deaktiviert:
                    self.hoerfassungen.anfordern(pfad, prioritaet=10, bereinigt=True)
            except (OSError, ValueError):
                pass

    def neu_alle(self):
        lade_env()
        if not self.quelle.lokal:
            raise ValueError('Neutranskription bitte auf dem NAS starten.')
        if not os.environ.get('GROQ_API_KEY'):
            raise ValueError('Groq-API-Schlüssel fehlt.')
        for r in sorted(self.aufnahmen(), key=lambda r: r.get('dauer') or 0):
            if not r.get('hat_audio', True):
                continue
            self.neu.einreihen(r['name'], self.audio_pfad(r['name']), r.get('dauer'))
        self.neu.starten()
        return self.neu.statistik()

    def aktiver_text(self, name, datei, text, korrekturen):
        """Aktive Neutranskription bzw. MossFormer- oder Roh-Fassung, gleich für detail() und dashboard()."""
        with self.text_lock:
            moss_aus = self.moss.moss_deaktiviert(name)
            aktiv = self.neu.aktive_segmente(name, datei, text.get('segments', []), korrekturen)
            moss_runs = self.moss.lesen(name, datei, mit_daten=False)
            roh_state = self.moss.roh_lesen(name, datei)
            moss_aktiv = None
            roh_aktiv = None
            if moss_aus:
                roh_aktiv = self.moss.roh_aktive_fassung(name, datei, korrekturen, roh_state)
            else:
                moss_aktiv = self.moss.aktive_fassung(name, datei, korrekturen, None)
        if moss_aus:
            segmente = roh_aktiv['segments'] if roh_aktiv else aktiv
        else:
            segmente = moss_aktiv['segments'] if moss_aktiv else aktiv
        text = {**text, 'segments': segmente}
        return text, moss_runs, moss_aktiv, moss_aus, roh_state, roh_aktiv

    def _detail_sig(self, eintrag):
        name = eintrag['name']
        lokal_sigs = []
        for base in (self.quelle.extra, self.quelle.lokal):
            if base:
                lokal_sigs.append(_datei_sig(base / 'transkripte' / eintrag['transkript']))
                lokal_sigs.append(_datei_sig(base / 'stimmprofile' / (name + '.stimmen.json')))
        lokale_datei = self._lokaler_audiopfad(eintrag.get('audio')) if eintrag.get('audio') else None
        lokal_sigs.append((str(lokale_datei), _datei_sig(lokale_datei)) if lokale_datei else None)
        return (
            self._dashboard_sig(),
            _datei_sig(self.wortzeiten.pfad),
            _datei_sig(self.honcho.pfad),
            _datei_sig(self.honcho.pfad.with_name(self.honcho.pfad.name + '-wal')),
            tuple(lokal_sigs),
        )

    def volltext(self, eintrag):
        """Korrigierter Text mit Sprechernamen für Suche/MCP; zwischengespeichert pro Fassung."""
        name = eintrag['name']
        sig = (self._dashboard_sig(), self._detail_sig(eintrag)[-1])
        cached = self._volltext_cache.get(name)
        if cached and cached[0] == sig:
            return cached[1]
        d = self.detail(name)
        daten = {
            'text': self.zusammenfassung_text(d),
            'personen': sorted({s['name'] for s in d['sprecher'] if s.get('name')}, key=str.casefold),
            'dauer': d.get('dauer'),
        }
        self._volltext_cache[name] = (sig, daten)
        return daten

    def suchen(self, anfrage, kategorie=None, person=None, von=None, bis=None, limit=20, treffer_je=5):
        """Alle Suchwörter müssen in der Aufnahme vorkommen; liefert passende Zeilen mit Zeitmarke."""
        woerter = [w for w in (anfrage or '').casefold().split() if w]
        eintraege = self.kategorien.beschriften(self.aufnahmen())
        if kategorie:
            eintraege = [e for e in eintraege if (e.get('kategorie') or '').casefold() == kategorie.casefold()]
        if von:
            eintraege = [e for e in eintraege if (e.get('aufgenommen') or e['name'])[:10] >= von]
        if bis:
            eintraege = [e for e in eintraege if (e.get('aufgenommen') or e['name'])[:10] <= bis]

        def pruefen(e):
            try:
                v = self.volltext(e)
            except Exception:
                return None
            if person and not any(person.casefold() in p.casefold() for p in v['personen']):
                return None
            gesamt = (e.get('titel') or '').casefold() + '\n' + v['text'].casefold()
            if not all(w in gesamt for w in woerter):
                return None
            zeilen = [z for z in v['text'].split('\n') if woerter and any(w in z.casefold() for w in woerter)]
            zeilen.sort(key=lambda z: -sum(w in z.casefold() for w in woerter))
            return {'name': e['name'], 'titel': e.get('titel'), 'aufgenommen': e.get('aufgenommen'),
                    'kategorie': e.get('kategorie'), 'personen': v['personen'], 'dauer': v['dauer'],
                    'treffer': [z[:400] for z in zeilen[:treffer_je]], 'trefferzahl': len(zeilen)}

        with ThreadPoolExecutor(max_workers=6) as pool:
            ergebnisse = [r for r in pool.map(pruefen, eintraege) if r]
        ergebnisse.sort(key=lambda r: r.get('aufgenommen') or r['name'], reverse=True)
        if woerter:
            ergebnisse.sort(key=lambda r: -r['trefferzahl'])
        return {'gesamt': len(ergebnisse), 'ergebnisse': ergebnisse[:max(1, min(int(limit), 100))]}

    def detail(self, name):
        eintrag = next((x for x in self.aufnahmen() if x['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        sig = self._detail_sig(eintrag)
        with self._detail_lock:
            cached = self._detail_cache.get(name)
            if cached and cached[0] == sig:
                return cached[1]
        profil = self.quelle.json('stimmprofile', name + '.stimmen.json')
        text = self.quelle.json('transkripte', eintrag['transkript'])
        modell = profil['modell']
        reviews = self.stimmen.reviews(name, modell)
        mehrere = self.stimmen.mehrere_personen(name, modell)
        keine = self.stimmen.keine_personen(name, modell)
        original = original_bereiche(text)
        basis = signatur(original)
        alle_aufteilungen = self.stimmen.aufteilungen(name, eintrag['transkript'], modell)
        korrekturen_zeit = [k for k in alle_aufteilungen if k['basis'] == basis]
        bereiche = anwenden(mit_unbekannten_bereichen(original, text), korrekturen_zeit)
        gesperrt = self.stimmen.lernsperren(name, modell)
        korrekturen = self.stimmen.textkorrekturen(name, eintrag['transkript'])
        hat_audio = bool(eintrag.get('audio'))
        neu_info = {'status': 'fehlt'}
        moss_runs = {}
        moss_aktiv = None
        moss_aus = self.moss.moss_deaktiviert(name)
        roh_state = {'status': 'fehlt', 'fortschritt': 0, 'error': ''}
        roh_aktiv = None
        lokale_datei = self._lokaler_audiopfad(eintrag.get('audio')) if hat_audio else None
        if lokale_datei:
            text, moss_runs, moss_aktiv, moss_aus, roh_state, roh_aktiv = self.aktiver_text(name, lokale_datei, text, korrekturen)
            neu_info = self.neu.lesen(name, lokale_datei)
            if moss_aus and roh_aktiv:
                neu_info = {'status': 'bereit', 'daten': roh_aktiv, 'geschuetzt': False}
            elif moss_aktiv:
                neu_info = {'status': 'bereit', 'daten': moss_aktiv, 'geschuetzt': False}
            bereiche = anwenden(mit_unbekannten_bereichen(original, text), korrekturen_zeit)
        bereich_index = BereichIndex(bereiche)
        segmente_text = []
        for i, segment in enumerate(text.get('segments', [])):
            original_seg = segment.get('text', '')
            korrektur = korrekturen.get(i)
            gueltig = korrektur and korrektur['original'] == original_seg
            anteile = text_bereiche(segment, bereich_index)
            segmente_text.append({**segment, 'bereiche': anteile, 'id': i, 'original': original_seg,
                'text': korrektur['text'] if gueltig else original_seg, 'korrigiert': bool(gueltig)})
        wortdaten = None
        audio_info = {'status': 'fehlt'}
        audio_clean = {'status': 'fehlt'}
        wortstatus = {'status': 'bereit', 'woerter': 0} if not hat_audio else {'status': 'fehlt'}
        if lokale_datei:
            try:
                audio_info = {**self.hoerfassungen.status(lokale_datei), 'version': self.hoerfassungen.ziel(lokale_datei).stem}
                audio_clean = {**self.hoerfassungen.status(lokale_datei, True), 'version': self.hoerfassungen.ziel(lokale_datei, True).stem}
                audio_basis = self.wortzeiten.basis(lokale_datei)
                wortdaten = self.wortzeiten.lesen(name, audio_basis)
                wortstatus = self.wortzeiten.status(name, audio_basis)
            except (OSError, ValueError):
                pass
        audio_dauer = text.get('audio_sekunden')
        if not isinstance(audio_dauer, (int, float)) or not math.isfinite(audio_dauer) or audio_dauer <= 0:
            audio_dauer = None
        eingebettet = gueltige_woerter([w for s in text.get('segments', []) for w in (s.get('words') or [])], audio_dauer)
        if neu_info.get('daten') is not None:
            wortdaten = neu_info['daten']
            wortstatus = {'status': 'bereit', 'woerter': len(wortdaten['words'])}
        wortquelle = wortdaten['words'] if wortdaten else eingebettet
        if wortquelle:
            wortstatus = {'status': 'bereit', 'woerter': len(wortquelle)}
        zuordnung = zuordnen(segmente_text, wortquelle) if wortquelle else [[] for _ in segmente_text]
        # Sprechergrenzen korrigierter Abschnitte kommen aus dem Originaltext (siehe bloecke()).
        korrigiert = [s for s in segmente_text if s['korrigiert']]
        original_woerter = dict(zip([s['id'] for s in korrigiert], zuordnen(
            [{'text': s['original'], 'start': s.get('start'), 'end': s.get('end')} for s in korrigiert],
            wortquelle))) if wortquelle and korrigiert else {}
        for segment, woerter in zip(segmente_text, zuordnung):
            segment['words'] = woerter
            segment['wortanzahl'] = len(segment['text'].split())
            segment['playback_start'] = woerter[0]['start'] if woerter else None
            segment['playback_end'] = woerter[-1]['end'] if woerter else None
            if woerter:
                segment['bereiche'] = text_bereiche({'start': segment['playback_start'],
                                                     'end': segment['playback_end']}, bereich_index)
        sprecher = []
        keys = list(profil['sprecher'])
        for bereich in bereiche:
            if bereich['speaker'] not in keys:
                keys.append(bereich['speaker'])
        for key in keys:
            p = profil['sprecher'].get(key, {})
            segmente = [s for s in bereiche if s['speaker'] == key]
            if not segmente:
                continue
            lernbar = bool(p.get('vektor')) and key not in gesperrt
            kandidaten = self.stimmen.vorschlaege(p['vektor'], modell, (name, key), limit=8) if lernbar else []
            sprecher.append({'id': key, 'name': reviews.get(key), 'bisher': p.get('name'),
                'sekunden': sum(s['end']-s['start'] for s in segmente),
                'clips': sorted(segmente, key=lambda s: s['end']-s['start'], reverse=True)[:3],
                'vorschlag': kandidaten[0] if kandidaten else None, 'vorschlaege': kandidaten,
                'lernbar': lernbar, 'manuell': key in gesperrt, 'mehrere_personen': key in mehrere, 'keine_person': key in keine, 'benennbar': True,
                'text': [s for s in segmente_text if any(b['speaker'] == key for b in s['bereiche'])][:4]})
        dauer = wortdaten['duration'] if wortdaten else (eintrag.get('dauer') or text.get('audio_sekunden'))
        if not isinstance(dauer, (int, float)) or not math.isfinite(dauer) or dauer <= 0:
            dauer = max([s['end'] for s in bereiche] + [s['end'] for s in segmente_text] + [0])
        honcho_info = self.honcho.alle_stati().get(name)
        result = {'name': name, 'titel': eintrag['titel'], 'titel_quelle': eintrag.get('titel_quelle', 'datei'), 'aufgenommen': eintrag['aufgenommen'],
                'quelle': eintrag.get('quelle'), 'hat_audio': hat_audio,
                'transkript_datei': eintrag['transkript'],
                'modell': modell, 'sprecher': sprecher, 'namen': self.stimmen.namen(),
                'audio': audio_info, 'audio_bereinigt': audio_clean,
                'moss': {p: {k: v for k, v in state.items() if k != 'daten'} for p, state in moss_runs.items()},
                'moss_deaktiviert': moss_aus,
                'ohne_moss': {k: v for k, v in roh_state.items() if k != 'daten'},
                'transkript_anbieter': (roh_aktiv or {}).get('anbieter') if moss_aus else (moss_aktiv or {}).get('anbieter'),
                'honcho': honcho_info,
                'neutranskript': {**{k: v for k, v in neu_info.items() if k != 'daten'},
                    'vergleich': '\n'.join(s['text'] for s in (neu_info.get('daten') or {}).get('segments', [])) if neu_info.get('geschuetzt') else None},
                'transkript': segmente_text, 'bloecke': bloecke(segmente_text, bereich_index, reviews, dauer, original_woerter), 'bereiche': bereiche, 'dauer': dauer, 'wortzeiten': wortstatus,
                'aufteilungen': korrekturen_zeit, 'aufteilung_basis': basis,
                'aufteilung_version': [k['id'] for k in alle_aufteilungen],
                'aufteilung_veraltet': len(alle_aufteilungen)-len(korrekturen_zeit)}
        if not (audio_info.get('status') in ('wartet', 'laeuft') or audio_clean.get('status') in ('wartet', 'laeuft')
                or wortstatus.get('status') in ('wartet', 'laeuft') or roh_state.get('status') in ('wartet', 'laeuft')):
            with self._detail_lock:
                if len(self._detail_cache) >= 16 and name not in self._detail_cache:
                    self._detail_cache.pop(next(iter(self._detail_cache)))
                self._detail_cache[name] = (sig, result)
        return result

    def detail_kompakt(self, name, seite=0, limit=40, focus_segment=None, extra=None):
        """Schlanke, seitenweise Fassung von detail() für den Browser (spart >95% Traffic bei langen Aufnahmen)."""
        d = self.detail(name)
        alle_bloecke = d['bloecke']
        limit = max(1, min(int(limit or 40), 200))
        gesamt = len(alle_bloecke)
        seiten = max(1, math.ceil(gesamt / limit)) if gesamt else 1
        focus_block_id = None
        if focus_segment is not None:
            idx = next((i for i, b in enumerate(alle_bloecke) if any(p['segment'] == focus_segment for p in b.get('parts', []))), None)
            if idx is not None:
                seite = idx // limit
                focus_block_id = alle_bloecke[idx]['id']
        seite = max(0, min(int(seite or 0), seiten - 1))
        ausschnitt = alle_bloecke[seite * limit:(seite + 1) * limit]
        if ausschnitt:
            p_start = min((b['start'] for b in ausschnitt if b.get('start') is not None), default=0)
            p_end = max((b['end'] for b in ausschnitt if b.get('end') is not None), default=d['dauer'])
            bereiche_seite = [b for b in d['bereiche'] if b['start'] <= p_end + 1 and b['end'] >= p_start - 1]
        else:
            bereiche_seite = []
        sprecher_kurz = [{k: v for k, v in sp.items() if k != 'text'} for sp in d['sprecher']]
        zusammenfassung = self.zusammenfassungen.lesen(d['name'], self.zusammenfassung_text(d))
        out = {
            **{k: v for k, v in d.items() if k not in {'transkript', 'bloecke', 'bereiche', 'sprecher'}},
            'sprecher': sprecher_kurz,
            'bloecke': ausschnitt,
            'bereiche': bereiche_seite,
            'bloecke_gesamt': gesamt,
            'seite': seite,
            'limit': limit,
            'seiten': seiten,
            'kompakt': True,
            'focus_block_id': focus_block_id,
            'block_zeiten': [[b['start'], b['end']] for b in alle_bloecke],
            'sprecher_zeiten': self.sprecher_zeiten(d['bereiche']),
            'zusammenfassung': zusammenfassung,
        }
        if extra:
            out.update(extra)
        return out

    @staticmethod
    def sprecher_zeiten(bereiche, luecke=1.5):
        """Kompakte Redebeiträge je Stimme für die Sprecher-Zeitleiste: {id: [[start, ende], ...]}.

        Direkt aufeinanderfolgende Bereiche derselben Stimme (Lücke < `luecke` s) zählen als ein Beitrag.
        """
        out = {}
        for b in sorted(bereiche, key=lambda x: x['start']):
            if b['speaker'] == '__unzugeordnet__' or b['end'] <= b['start']:
                continue
            liste = out.setdefault(b['speaker'], [])
            if liste and b['start'] - liste[-1][1] < luecke:
                liste[-1][1] = max(liste[-1][1], round(b['end'], 2))
            else:
                liste.append([round(b['start'], 2), round(b['end'], 2)])
        return out

    def audio_pfad(self, name, eintrag=None):
        eintrag = eintrag or next((r for r in self.aufnahmen() if r['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        if not eintrag.get('audio'):
            raise ValueError('Diese Aufnahme enthält nur ein Transkript ohne Audiodatei.')
        pfad = self._lokaler_audiopfad(eintrag['audio'])
        if not pfad:
            raise ValueError('Die Wortzeiten können direkt auf dem NAS mit den lokalen Audiodateien erstellt werden.')
        return pfad

    @staticmethod
    def zusammenfassung_text(detail):
        namen = {s['id']: s['name'] or 'Unbekannte Person' for s in detail['sprecher']}
        return '\n'.join(f"[{s['start']:.2f}] " +
            ', '.join(dict.fromkeys(namen.get(b['speaker'], 'Unbekannte Person') for b in s['bereiche'])) +
            ': ' + s['text'] for s in detail['transkript'])

    def dashboard(self):
        aufnahmen = self.aufnahmen()
        sig = self._dashboard_sig()
        cached = self._dashboard_cache
        if cached and cached[0] == sig:
            return cached[1]
        batch = self._review_batch()
        alle_reviews, alle_mehrere = batch['reviews'], batch['mehrere']
        offen, bestaetigt, stimmen_gesamt, fehler, mehrere_gesamt, offene_stimmen = [], 0, 0, 0, 0, 0
        # Der NAS liest diese kleinen JSON-Dateien lokal. Keine Audioabrufe.
        def zaehlen(eintrag):
            try:
                name = eintrag['name']
                modell, text, bereiche = self._bereiche_fuer(eintrag, batch)
                namen = alle_reviews.get((name, modell), {})
                mehr = alle_mehrere.get((name, modell), set())
                ids = {b['speaker'] for b in bereiche}
                offen_ids = {sp for sp in ids if not namen.get(sp) and sp not in mehr}
                mehr_ids = {sp for sp in ids if sp in mehr and not namen.get(sp)}
                erster = next((b for b in bereiche if b['speaker'] in offen_ids), None)
                segment = next((i for i, s in enumerate(text.get('segments', [])) if erster and
                                s['start'] < erster['end'] and s['end'] > erster['start']), 0)
                return eintrag, len(ids), len(offen_ids), len(mehr_ids), segment
            except (OSError, ValueError, KeyError, TypeError):
                return eintrag, None, 0, 0, 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            for eintrag, anzahl, offen_anzahl, mehr_anzahl, segment in pool.map(zaehlen, aufnahmen):
                if anzahl is None:
                    fehler += 1
                    continue
                stimmen_gesamt += anzahl
                bestaetigt += anzahl - offen_anzahl - mehr_anzahl
                mehrere_gesamt += mehr_anzahl
                offene_stimmen += offen_anzahl
                if offen_anzahl:
                    offen.append({**eintrag, 'offen': offen_anzahl, 'segment': segment})
        result = {
            'aufnahmen_gesamt': len(aufnahmen),
            'personen_gesamt': len(self.stimmen.namen()),
            'zuordnungen_bestaetigt': bestaetigt,
            'stimmen_gesamt': stimmen_gesamt,
            'offene_stimmen': offene_stimmen,
            'mehrere_gesamt': mehrere_gesamt,
            'offene_aufnahmen': offen,
            'nicht_geladen': fehler,
        }
        self._dashboard_cache = (sig, result)
        return result

    def _review_batch(self):
        """Alle Review-Tabellen einmalig laden statt N SQLite-Verbindungen pro Aufnahme."""
        return {
            'reviews': self.stimmen.alle_reviews(),
            'aufteilungen': self.stimmen.alle_aufteilungen(),
            'korrekturen': self.stimmen.alle_textkorrekturen(),
            'mehrere': self.stimmen.alle_mehrere_personen(),
            'moss': self.moss.alle_status_kurz(),
            'neu_hat_daten': bool(self.neu.statistik()['fertig']),
        }

    def _bereiche_fuer(self, eintrag, batch):
        """Aktive Sprecherbereiche einer Aufnahme wie in detail(), aber ohne Wortzeiten/Audio."""
        name = eintrag['name']
        profil = self.quelle.json('stimmprofile', name + '.stimmen.json')
        text = self.quelle.json('transkripte', eintrag['transkript'])
        modell = profil['modell']
        original = original_bereiche(text)
        basis = signatur(original)
        korrekturen = [k for k in batch['aufteilungen'].get((name, eintrag['transkript'], modell), [])
                       if k['basis'] == basis]
        hat_override = (
            batch['neu_hat_daten']
            or name in batch['moss']['hat_moss']
            or name in batch['moss']['hat_roh']
        )
        if hat_override and eintrag.get('audio'):
            lokale_datei = self._lokaler_audiopfad(eintrag['audio'])
            if lokale_datei:
                # Dieselben aktiven Segmente wie detail(), sonst stimmen Zähler und Sprung nicht.
                text = self.aktiver_text(
                    name, lokale_datei, text,
                    batch['korrekturen'].get((name, eintrag['transkript']), {}),
                )[0]
        return modell, text, anwenden(mit_unbekannten_bereichen(original, text), korrekturen)

    def personen(self):
        """Alle Personen mit ihren Aufnahmen, Sprechanteil und Redebeiträgen; plus offene Stimmen."""
        sig = self._dashboard_sig()
        cached = getattr(self, '_personen_cache', None)
        if cached and cached[0] == sig:
            return cached[1]
        aufnahmen = self.aufnahmen()
        batch = self._review_batch()
        markierungen = self.stimmen.alle_markierungen()

        def sammeln(eintrag):
            try:
                modell, _, bereiche = self._bereiche_fuer(eintrag, batch)
            except (OSError, ValueError, KeyError, TypeError):
                return eintrag, None
            namen = batch['reviews'].get((eintrag['name'], modell), {})
            marken = markierungen.get((eintrag['name'], modell), {})
            stimmen = {}
            for b in bereiche:
                if b['speaker'] == '__unzugeordnet__':
                    continue
                st = stimmen.setdefault(b['speaker'], {'sprecher': b['speaker'], 'sekunden': 0.0,
                                                       'beitraege': 0, 'start': b['start']})
                st['sekunden'] += max(0.0, b['end'] - b['start'])
                st['beitraege'] += 1
                st['start'] = min(st['start'], b['start'])
            for sp, st in stimmen.items():
                st['sekunden'] = round(st['sekunden'], 1)
                st['name'] = namen.get(sp)
                st['status'] = 'benannt' if st['name'] else (marken.get(sp) or 'offen')
            return eintrag, sorted(stimmen.values(), key=lambda x: x['start'])

        personen = {n: {'name': n, 'aufnahmen': [], 'stimmen': [], 'sekunden': 0.0, 'beitraege': 0, 'zuletzt': None}
                    for n in self.stimmen.namen()}
        offen = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for eintrag, stimmen in pool.map(sammeln, aufnahmen):
                if stimmen is None:
                    continue
                kopf = {'aufnahme': eintrag['name'], 'titel': eintrag.get('titel'),
                        'aufgenommen': eintrag.get('aufgenommen'), 'dauer': eintrag.get('dauer')}
                for st in stimmen:
                    if st['status'] == 'offen':
                        offen.append({**kopf, **st})
                    if not st['name']:
                        continue
                    p = personen.setdefault(st['name'], {'name': st['name'], 'aufnahmen': [], 'stimmen': [],
                                                         'sekunden': 0.0, 'beitraege': 0, 'zuletzt': None})
                    p['stimmen'].append({**kopf, **st})
                    p['sekunden'] += st['sekunden']
                    p['beitraege'] += st['beitraege']
        datum = lambda x: x.get('aufgenommen') or x['aufnahme']
        for p in personen.values():
            p['stimmen'].sort(key=datum, reverse=True)
            # 'aufnahmen' bleibt eine Namensliste (MCP-Werkzeug "personen" zählt sie).
            p['aufnahmen'] = list(dict.fromkeys(s['aufnahme'] for s in p['stimmen']))
            p['sekunden'] = round(p['sekunden'], 1)
            p['zuletzt'] = datum(p['stimmen'][0]) if p['stimmen'] else None
        offen.sort(key=datum, reverse=True)
        result = {'personen': sorted(personen.values(), key=lambda p: (-len(p['aufnahmen']), p['name'].casefold())),
                  'offen': offen}
        self._personen_cache = (sig, result)
        return result

    def schnellzuordnung(self, limit=50, modus='alle'):
        """Liefert kurze, direkt abspielbare Stimmproben offener Sprecher für die 1-Klick-Zuordnung."""
        aufnahmen = self.aufnahmen()
        sig = self._dashboard_sig()
        cached = self._triage_cache.get(modus)
        if cached and cached[0] == sig:
            full = cached[1]
            return {
                'offen_gesamt': full['offen_gesamt'],
                'mehrere_gesamt': full['mehrere_gesamt'],
                'namen': full['namen'],
                'eintraege': full['eintraege'][:max(1, min(int(limit or 50), 200))],
            }
        alle_reviews = self.stimmen.alle_reviews()
        alle_aufteilungen = self.stimmen.alle_aufteilungen()
        alle_mehrere = self.stimmen.alle_mehrere_personen()
        moss_deaktiviert = self.moss.alle_deaktiviert()
        alle_gesperrt = {}
        with self.stimmen.db() as db:
            for r in db.execute('SELECT aufnahme, modell, sprecher FROM lernsperren'):
                alle_gesperrt.setdefault((r['aufnahme'], r['modell']), set()).add(r['sprecher'])
        eintraege = []
        mehrere_gesamt = 0
        for eintrag in aufnahmen:
            if not eintrag.get('audio'):
                continue
            name = eintrag['name']
            lokale_datei = self._lokaler_audiopfad(eintrag.get('audio'))
            hat_moss = bool(lokale_datei and (self.moss.audio / (self.moss.basis(lokale_datei) + '.mp3')).is_file())
            try:
                profil = self.quelle.json('stimmprofile', name + '.stimmen.json')
                text = self.quelle.json('transkripte', eintrag['transkript'])
            except (OSError, ValueError):
                continue
            modell = profil['modell']
            reviews = alle_reviews.get((name, modell), {})
            mehr = alle_mehrere.get((name, modell), set())
            gesperrt = alle_gesperrt.get((name, modell), set())
            original = original_bereiche(text)
            basis = signatur(original)
            korrekturen = [k for k in alle_aufteilungen.get((name, eintrag['transkript'], modell), [])
                           if k['basis'] == basis]
            bereiche = anwenden(mit_unbekannten_bereichen(original, text), korrekturen)
            segmente = text.get('segments', [])
            sprecher_ids = list(dict.fromkeys([b['speaker'] for b in bereiche]))
            for sp_id in sprecher_ids:
                if sp_id == '__unzugeordnet__':
                    continue
                if reviews.get(sp_id):
                    continue
                if sp_id in mehr:
                    mehrere_gesamt += 1
                    continue
                sp_bereiche = [b for b in bereiche if b['speaker'] == sp_id and (b['end'] - b['start']) >= 0.4]
                if not sp_bereiche:
                    continue
                # Bevorzuge klare Ausschnitte (5–12 s) und wähle bis zu 10 verteilte Stellen derselben Stimme.
                def clip_rang(b):
                    d = b['end'] - b['start']
                    klasse = 0 if 5.0 <= d <= 12.0 else (1 if 3.0 <= d < 5.0 or d > 12.0 else 2)
                    return (klasse, -min(d, 15.0))
                sortiert = sorted(sp_bereiche, key=clip_rang)
                top_clips = []
                for c in sortiert:
                    if len(top_clips) >= 10:
                        break
                    if all(abs(c['start'] - x['start']) >= 15.0 for x in top_clips):
                        top_clips.append(c)
                if len(top_clips) < 10:
                    bereits = {id(x) for x in top_clips}
                    for c in sortiert:
                        if len(top_clips) >= 10:
                            break
                        if id(c) not in bereits:
                            top_clips.append(c)
                clips = []
                for idx, c in enumerate(top_clips):
                    dauer_c = round(min(c['end'] - c['start'], 12.0), 2)
                    ende_c = round(c['start'] + dauer_c, 2)
                    zitate = [
                        s['text'].strip() for s in segmente
                        if s.get('text', '').strip() and s['start'] < ende_c and s['end'] > c['start']
                    ]
                    clips.append({
                        'index': idx,
                        'start': round(c['start'], 2),
                        'ende': ende_c,
                        'dauer': dauer_c,
                        'text': ' '.join(zitate)[:260],
                    })
                p = profil.get('sprecher', {}).get(sp_id, {})
                lernbar = bool(p.get('vektor')) and sp_id not in gesperrt
                vorschlaege = self.stimmen.vorschlaege(p['vektor'], modell, (name, sp_id), limit=6) if lernbar else []
                top_score = vorschlaege[0]['aehnlichkeit'] if vorschlaege else 0.0
                if modus == 'vorschlag' and not vorschlaege:
                    continue
                if modus == 'ohne_vorschlag' and vorschlaege:
                    continue
                eintraege.append({
                    'aufnahme': name,
                    'titel': eintrag['titel'],
                    'aufgenommen': eintrag['aufgenommen'],
                    'dauer_aufnahme': eintrag.get('dauer'),
                    'sprecher': sp_id,
                    'modell': modell,
                    'sekunden': round(sum(b['end'] - b['start'] for b in sp_bereiche), 1),
                    'lernbar': lernbar,
                    'hat_moss': hat_moss,
                    'moss_deaktiviert': name in moss_deaktiviert,
                    'clips': clips,
                    'vorschlaege': vorschlaege,
                    'top_score': top_score,
                })
        # Höchste Stimmähnlichkeit / meiste Redezeit zuerst -> maximaler Durchsatz.
        eintraege.sort(key=lambda x: (-x['top_score'], -x['sekunden'], x['aufnahme']))
        offen_gesamt = len(eintraege)
        full = {
            'offen_gesamt': offen_gesamt,
            'mehrere_gesamt': mehrere_gesamt,
            'namen': self.stimmen.namen(),
            'eintraege': eintraege,
        }
        self._triage_cache[modus] = (sig, full)
        return {
            **full,
            'eintraege': eintraege[:max(1, min(int(limit or 50), 200))],
        }

    def honcho_uebersicht(self):
        aufnahmen = self.aufnahmen()
        alle_reviews = self.stimmen.alle_reviews()
        alle_stati = self.honcho.alle_stati()
        cfg = self.honcho.oeffentliche_config()
        liste = []
        for r in aufnahmen:
            name = r['name']
            try:
                profil = self.quelle.json('stimmprofile', name + '.stimmen.json')
                modell = profil['modell']
                sprecher_ids = list(profil.get('sprecher', {}).keys())
            except (OSError, ValueError, KeyError):
                modell = ''
                sprecher_ids = []
            reviews = alle_reviews.get((name, modell), {})
            benannt = sum(1 for sid in sprecher_ids if reviews.get(sid))
            sync = alle_stati.get(name)
            liste.append({
                'name': name,
                'titel': r['titel'],
                'aufgenommen': r['aufgenommen'],
                'dauer': r.get('dauer'),
                'hat_audio': bool(r.get('audio')),
                'quelle': r.get('quelle'),
                'sprecher_gesamt': len(sprecher_ids),
                'sprecher_benannt': benannt,
                'alle_benannt': bool(sprecher_ids) and benannt >= len(sprecher_ids),
                'sync': sync,
            })
        return {
            'config': cfg,
            'batch': self.honcho.batch_status(),
            'personen': self.stimmen.namen(),
            'aufnahmen': liste,
        }

    def moss_modus_setzen(self, name, aktiv, neu_transkribieren=True, erzwingen=False):
        eintrag = next((x for x in self.aufnahmen() if x['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        self.moss.setze_moss_aktiv(name, bool(aktiv))
        if not aktiv and eintrag.get('audio'):
            lokale_datei = self._lokaler_audiopfad(eintrag['audio'])
            if lokale_datei:
                self.hoerfassungen.anfordern(lokale_datei, prioritaet=0, bereinigt=False)
                if neu_transkribieren:
                    self.moss.roh_einreihen(name, lokale_datei, eintrag.get('dauer'), erzwingen=bool(erzwingen))
        self._dashboard_cache = None
        return self.detail(name)

    def aufteilen(self, data):
        name = data['aufnahme']
        d = self.detail(name)
        args = (name, d['transkript_datei'], d['modell'], d['aufteilung_basis'], data.get('version'))
        if data.get('aktion') == 'zurueck':
            self.stimmen.aufteilen(*args, zurueck=True)
        else:
            quelle, ziel = data['quelle'], data['ziel']
            ids = {s['id'] for s in d['sprecher']}
            if (quelle not in ids and quelle != '__bereich__') or (ziel != 'neu' and ziel not in ids):
                raise ValueError('Bitte einen vorhandenen oder neuen Sprecher auswählen.')
            if ziel == quelle:
                raise ValueError('Quell- und Zielsprecher müssen verschieden sein.')
            start, ende = zeitwert(data['start']), zeitwert(data['ende'])
            if start >= ende or ende > d['dauer']:
                raise ValueError('Bitte einen Bereich mit Start vor Ende innerhalb der Aufnahme wählen.')
            if not any((quelle == '__bereich__' or s['speaker'] == quelle) and s['start'] < ende and s['end'] > start for s in d['bereiche']):
                raise ValueError('Der gewählte Sprecher spricht in diesem Zeitbereich nicht.')
            neuer_name = data.get('name') if ziel == 'neu' else None
            if ziel == 'neu':
                if not isinstance(neuer_name,str) or not neuer_name.strip():
                    raise ValueError('Bitte den Namen für den neuen Sprecher eingeben.')
                ziel = 'manuell_' + secrets.token_hex(8)
            self.stimmen.aufteilen(*args, quelle=quelle, ziel=ziel, start=start, ende=ende, name=neuer_name,
                quellen={b['speaker'] for b in d['bereiche'] if b['start'] < ende and b['end'] > start} if quelle == '__bereich__' else None)
        return self.detail(name)

    def abschnitt_benennen(self, d, speaker, block_id, neuer_name):
        """Einen einzelnen Abschnitt einer schon benannten Stimme einer anderen Person zuordnen."""
        neuer_name = neuer_name.strip()
        if len(neuer_name) > 120:
            raise ValueError('Bitte einen Namen mit 1–120 Zeichen eingeben.')
        block = next((b for b in d['bloecke'] if b['id'] == block_id), None)
        if not block or speaker not in block['speaker_ids']:
            raise ValueError('Dieser Abschnitt wurde inzwischen geändert. Bitte die Aufnahme neu öffnen.')
        start, ende = block['start'], block['end']
        if start is None or ende is None:
            raise ValueError('Für diesen Abschnitt fehlen noch Zeitangaben. Bitte später erneut versuchen.')
        ende = min(ende, d['dauer'])
        if start >= ende:
            raise ValueError('Für diesen Abschnitt fehlen noch Zeitangaben. Bitte später erneut versuchen.')
        schluessel = neuer_name.casefold()
        ziel = next((s['id'] for s in d['sprecher'] if s['id'] != speaker and s['name']
                     and s['name'].strip().casefold() == schluessel), 'neu')
        return self.aufteilen({'aufnahme': d['name'], 'quelle': speaker, 'ziel': ziel, 'start': start,
                               'ende': ende, 'name': neuer_name, 'version': d['aufteilung_version']})

    @lru_cache(maxsize=128)
    def audio_url(self, datei):
        url = self.quelle.share + '/audio/' + urllib.parse.quote(datei, safe='')
        # Keine stundenlange Aufnahme als stillen Fallback herunterladen.
        req = urllib.request.Request(url, headers={'Range': 'bytes=0-0'})
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status != 206 or not r.headers.get('Content-Range', '').startswith('bytes 0-0/'):
                raise ValueError('Der Audio-Share unterstützt keine Teilabrufe. Stimmprobe kann nicht schnell geladen werden.')
            r.read(1)
        return url

    @lru_cache(maxsize=384)
    def _clip_mp3(self, pfad_str, start, dauer):
        """Extrem schnelles Ausschneiden ohne Re-Encoding aus fertigen MP3-Hörfassungen/MossFormer2."""
        with self.clip_lock:
            p = subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(start),
                 '-i', pfad_str, '-t', str(dauer), '-c:a', 'copy', '-f', 'mp3', 'pipe:1'],
                capture_output=True, timeout=30, check=True,
            )
        return p.stdout

    def clip_ausschnitt(self, name, start, ende, moss=False):
        """Schneller Audio-Ausschnitt ohne detail()-Neuberechnung, optional mit MossFormer2."""
        eintrag = next((r for r in self.aufnahmen() if r['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        if not eintrag.get('audio'):
            raise ValueError('Diese Aufnahme enthält keine Audiodatei.')
        dauer_ges = eintrag.get('dauer')
        if not isinstance(dauer_ges, (int, float)) or not math.isfinite(dauer_ges) or dauer_ges <= 0:
            text = self.quelle.json('transkripte', eintrag['transkript'])
            dauer_ges = text.get('audio_sekunden')
            if not isinstance(dauer_ges, (int, float)) or not math.isfinite(dauer_ges) or dauer_ges <= 0:
                bereiche = original_bereiche(text)
                dauer_ges = max([b['end'] for b in bereiche] + [s.get('end', 0) for s in text.get('segments', [])] + [0])
        if not start < ende <= dauer_ges + 0.05:
            raise ValueError('Bitte Start und Ende innerhalb der Aufnahme wählen.')
        dauer = min(ende - start, 15.0)
        lokal = self._lokaler_audiopfad(eintrag['audio'])
        if lokal:
            kandidaten = []
            if moss:
                kandidaten.append(self.moss.audio / (self.moss.basis(lokal) + '.mp3'))
                kandidaten.append(self.hoerfassungen.ziel(lokal, bereinigt=True))
            kandidaten.append(self.hoerfassungen.ziel(lokal, bereinigt=False))
            for mp3 in kandidaten:
                if mp3.is_file():
                    return self._clip_mp3(str(mp3), round(start, 2), round(dauer, 2)), 'audio/mpeg'
        return self.clip(eintrag['audio'], start, dauer), 'audio/wav'

    @lru_cache(maxsize=256)
    def clip(self, datei, start, dauer):
        if Path(datei).name != datei or datei in {'.', '..'}:
            raise ValueError('Ungültiger Dateiname.')
        with self.clip_lock:
            lokal = self._lokaler_audiopfad(datei)
            optionen = []
            if lokal:
                quelle = str(lokal)
            else:
                if self.quelle.lokal:
                    raise ValueError('Lokale Audiodatei nicht gefunden.')
                quelle = self.audio_url(datei)
                # Kleine, begrenzte HTTP-Range-Anfragen: Header, Suchposition und
                # die wenigen Sekunden Audio. Auch kein großer Read-ahead-Download.
                optionen = ['-rw_timeout', '15000000', '-seekable', '1',
                    '-multiple_requests', '1', '-request_size', '65536',
                    '-initial_request_size', '65536']
            p = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(start),
                *optionen, '-i', quelle, '-t', str(dauer), '-ac', '1',
                '-ar', '16000', '-f', 'wav', 'pipe:1'],
                capture_output=True, timeout=60, check=True)
        return p.stdout

    def html_laden(self, prefix=''):
        pfad = BASIS / 'review_ui.html'
        sig = _datei_sig(pfad)
        cached = self._html_cache
        if cached and cached[0] == (sig, prefix):
            return cached[1], cached[2]
        html = pfad.read_text(encoding='utf-8')
        if prefix:
            html = html.replace('<style>', f'<base href="{prefix}/"><style>', 1)
        raw = html.encode('utf-8')
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        self._html_cache = ((sig, prefix), raw, etag)
        return raw, etag

    def _titel_aufloesen(self, eintrag, daten=None, titel_cache=None):
        """Titel und Quelle nach Rangfolge bestimmen: manuell > soundcore > titel.sqlite3 > Transkript > Dateiname."""
        name = eintrag['name']
        if titel_cache is None:
            titel_cache = self.titel.eintraege()
        if daten is None:
            daten = {}
            try:
                daten = self.quelle.json('audio', name + '.json')
            except (OSError, ValueError):
                pass
        gespeichert = titel_cache.get(name)
        if gespeichert and gespeichert.get('quelle') == 'manuell' and gespeichert.get('titel'):
            return gespeichert['titel'], 'manuell'
        if brauchbarer_titel(daten.get('title')):
            return daten['title'], 'soundcore'
        if gespeichert and gespeichert.get('titel'):
            return gespeichert['titel'], gespeichert.get('quelle') or 'ki'
        try:
            transkript = self.quelle.json('transkripte', eintrag['transkript'])
            kandidat = transkript.get('titel')
            if brauchbarer_titel(kandidat):
                return kandidat, 'ki'
        except (OSError, ValueError):
            pass
        # Bereits aussagekräftige Dateinamen bleiben auch ohne Metadaten lesbar.
        rest = name.split('_', 2)[-1]
        if brauchbarer_titel(rest):
            return rest.replace('-', ' ').replace('_', ' '), 'datei'
        return 'Noch kein KI-Titel', 'datei'

    def titel_setzen(self, name, titel):
        """Manuellen Titel setzen (nicht leer) oder entfernen (leer → zurück auf automatisch)."""
        eintrag = next((r for r in self.aufnahmen() if r['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        if titel is not None and not isinstance(titel, str):
            raise ValueError('Bitte einen Titel mit 1–150 Zeichen eingeben.')
        bereinigt = titel.strip() if isinstance(titel, str) else ''
        if bereinigt:
            neuer_titel = self.titel.manuell_setzen(name, bereinigt)
            neue_quelle = 'manuell'
        else:
            self.titel.manuell_entfernen(name)
            neuer_titel, neue_quelle = self._titel_aufloesen(eintrag)
        with self.lock:
            if self.index is not None and name in self.index:
                self.index[name]['titel'] = neuer_titel
                self.index[name]['titel_quelle'] = neue_quelle
            self._index_version += 1
            self._dashboard_cache = None
        with self._detail_lock:
            self._detail_cache.pop(name, None)
        self._volltext_cache.pop(name, None)
        return {'ok': True, 'titel': neuer_titel, 'titel_quelle': neue_quelle}

    def zusammenfassen_und_benennen(self, name, dry_run=False):
        """Fehlende Zusammenfassung erstellen und daraus ggf. den Titel ableiten."""
        d = self.detail(name)
        hat_text = any((s.get('text') or '').strip() for s in d.get('transkript', []))
        text = self.zusammenfassung_text(d) if hat_text else ''
        if not text.strip():
            return {
                'name': name,
                'zusammenfassung': 'uebersprungen',
                'titel': 'uebersprungen',
                'neuer_titel': None,
            }
        vorhanden = self.zusammenfassungen.lesen(name, text)
        if vorhanden is None:
            zusammenfassung_status = 'neu'
            if dry_run:
                zusammenfassung_text = None
            else:
                erstellt = self.zusammenfassungen.erstellen(name, text)
                zusammenfassung_text = erstellt['text']
        else:
            zusammenfassung_status = 'vorhanden'
            zusammenfassung_text = vorhanden['text']

        eintrag_titel = self.titel.eintraege().get(name)
        gesperrt = (
            d.get('titel_quelle') in ('manuell', 'soundcore')
            or bool(eintrag_titel and eintrag_titel.get('quelle') == 'manuell')
        )
        neuer_titel = None
        if gesperrt:
            titel_status = 'gesperrt'
        elif dry_run:
            if zusammenfassung_status == 'neu':
                titel_status = 'neu'
            else:
                basis = hashlib.sha256((zusammenfassung_text or '').encode()).hexdigest()
                if (eintrag_titel and eintrag_titel.get('quelle') == 'zusammenfassung'
                        and eintrag_titel.get('basis') == basis):
                    titel_status = 'aktuell'
                else:
                    titel_status = 'neu'
        else:
            if not (zusammenfassung_text or '').strip():
                titel_status = 'uebersprungen'
            else:
                basis = hashlib.sha256(zusammenfassung_text.encode()).hexdigest()
                if (eintrag_titel and eintrag_titel.get('quelle') == 'zusammenfassung'
                        and eintrag_titel.get('basis') == basis):
                    titel_status = 'aktuell'
                else:
                    lade_env()
                    api_key = os.environ.get('GROQ_API_KEY')
                    if not api_key:
                        raise ValueError('Groq-API-Schlüssel fehlt.')
                    kandidat = titel_aus_zusammenfassung(zusammenfassung_text, api_key)
                    if self.titel.automatisch_setzen(name, kandidat, quelle='zusammenfassung', basis=basis):
                        with self.lock:
                            if self.index is not None and name in self.index:
                                self.index[name]['titel'] = kandidat
                                self.index[name]['titel_quelle'] = 'zusammenfassung'
                            self._index_version += 1
                            self._dashboard_cache = None
                        with self._detail_lock:
                            self._detail_cache.pop(name, None)
                        self._volltext_cache.pop(name, None)
                        titel_status = 'neu'
                        neuer_titel = kandidat
                    else:
                        titel_status = 'gesperrt'
        return {
            'name': name,
            'zusammenfassung': zusammenfassung_status,
            'titel': titel_status,
            'neuer_titel': neuer_titel,
        }

    def nachholen(self, limit=None, dry_run=False, pause=2.0, stop=None, fortschritt=None, seit=None):
        """Idempotenter Backfill über alle Aufnahmen (neueste zuerst); `seit` (JJJJ-MM-TT) begrenzt auf neuere."""
        datum = lambda r: (r.get('aufgenommen') or r['name'])[:10]
        eintraege = sorted(
            (r for r in self.aufnahmen() if not seit or datum(r) >= seit),
            key=lambda r: r.get('aufgenommen') or r['name'],
            reverse=True,
        )
        verarbeitet = 0
        uebersprungen = 0
        fehler = 0
        fehler_in_folge = 0
        details = []
        braucht_pause = False
        # Schnelle Vorprüfung nur über die Datenbanken: erledigte Aufnahmen nicht erst mit
        # dem teuren detail() laden (die Hintergrundschleife läuft alle 15 Minuten über alles).
        vorhandene = self.zusammenfassungen.alle()
        titel_eintraege = self.titel.eintraege()

        def erledigt(eintrag):
            text = vorhandene.get(eintrag['name'])
            if text is None:
                return False
            if eintrag.get('titel_quelle') in ('manuell', 'soundcore'):
                return True
            t = titel_eintraege.get(eintrag['name']) or {}
            return t.get('quelle') == 'manuell' or (
                t.get('quelle') == 'zusammenfassung' and t.get('basis') == hashlib.sha256(text.encode()).hexdigest())

        for eintrag in eintraege:
            if stop and stop.is_set():
                break
            if limit is not None and verarbeitet >= limit:
                break
            if erledigt(eintrag):
                uebersprungen += 1
                continue
            if braucht_pause and pause and pause > 0 and not dry_run:
                if stop:
                    if stop.wait(pause):
                        break
                else:
                    time.sleep(pause)
                braucht_pause = False
            name = eintrag['name']
            try:
                res = self.zusammenfassen_und_benennen(name, dry_run=dry_run)
            except Exception as exc:
                fehler += 1
                fehler_in_folge += 1
                eintrag_fehler = {
                    'name': name,
                    'zusammenfassung': 'fehler',
                    'titel': 'fehler',
                    'neuer_titel': None,
                    'fehler': str(exc),
                }
                details.append(eintrag_fehler)
                print(f'Auto-Zusammenfassung {name}: {exc}', file=sys.stderr, flush=True)
                if fortschritt:
                    fortschritt(eintrag_fehler)
                if fehler_in_folge >= 5:
                    print('Auto-Zusammenfassung: 5 Fehler in Folge, breche ab.', file=sys.stderr, flush=True)
                    break
                braucht_pause = True
                continue
            details.append(res)
            if fortschritt:
                fortschritt(res)
            if res['zusammenfassung'] == 'neu' or res['titel'] == 'neu':
                verarbeitet += 1
                fehler_in_folge = 0
                braucht_pause = True
            else:
                uebersprungen += 1

        return {
            'verarbeitet': verarbeitet,
            'uebersprungen': uebersprungen,
            'fehler': fehler,
            'details': details,
        }

    def zusammenfassungen_automatisch(self, stop=None):
        """Hintergrundschleife: fasst neue Aufnahmen regelmäßig zusammen und benennt sie."""
        if not self.quelle.lokal:
            return
        while not (stop and stop.is_set()):
            try:
                lade_env()
                if os.environ.get('GROQ_API_KEY'):
                    self.aufnahmen(neu=True)
                    # Nur neue Aufnahmen automatisch; das Archiv läuft bewusst über --nachholen.
                    try:
                        tage = max(0, int(env('AUTO_ZUSAMMENFASSUNG_TAGE', '14') or 14))
                    except ValueError:
                        tage = 14
                    seit = (datetime.date.today() - datetime.timedelta(days=tage)).isoformat() if tage else None
                    self.nachholen(stop=stop, seit=seit)
            except Exception as exc:
                print(f'Auto-Zusammenfassung: {exc}', file=sys.stderr, flush=True)
            roh = env('AUTO_ZUSAMMENFASSUNG_MINUTEN') or os.environ.get('AUTO_ZUSAMMENFASSUNG_MINUTEN') or '15'
            try:
                minuten = max(1.0, float(roh))
            except (TypeError, ValueError):
                minuten = 15.0
            intervall = minuten * 60.0
            if stop:
                if stop.wait(intervall):
                    break
            else:
                time.sleep(intervall)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 15

    def antwort(self, status, daten, typ='application/json; charset=utf-8', etag=None, cache_control='no-store'):
        if not isinstance(daten, bytes):
            daten = json.dumps(daten, ensure_ascii=False, separators=(',', ':')).encode()
        if etag and self.headers.get('If-None-Match') == etag:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', cache_control)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        komprimiert = False
        gzip_erlaubt = self.gzip_erlaubt(self.headers.get('Accept-Encoding', ''))
        if len(daten) >= 1024 and (typ.startswith('application/json') or typ.startswith('text/')) and gzip_erlaubt:
            gepackt = gzip.compress(daten, compresslevel=6, mtime=0)
            if len(gepackt) < len(daten):
                daten, komprimiert = gepackt, True
        self.send_response(status)
        self.send_header('Vary', 'Accept-Encoding')
        if komprimiert:
            self.send_header('Content-Encoding', 'gzip')
        if etag:
            self.send_header('ETag', etag)
        self.send_header('Content-Type', typ)
        self.send_header('Content-Length', str(len(daten)))
        self.send_header('Cache-Control', cache_control)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(daten)

    @staticmethod
    def gzip_erlaubt(akzeptiert):
        for part in akzeptiert.split(','):
            coding, *parameter = [x.strip() for x in part.split(';')]
            if coding.lower() != 'gzip':
                continue
            gewicht = 1.0
            for param in parameter:
                schluessel, _, wert = param.partition('=')
                if schluessel.strip().lower() == 'q':
                    try:
                        gewicht = float(wert.strip())
                    except ValueError:
                        gewicht = 0.0
            if gewicht > 0:
                return True
        return False

    def route(self):
        url = urllib.parse.urlsplit(self.path)
        pfad = url.path
        prefix = getattr(self.server, 'base_path', '')
        if prefix and (pfad == prefix or pfad.startswith(prefix + '/')):
            pfad = pfad[len(prefix):] or '/'
        return pfad, urllib.parse.parse_qs(url.query)

    @property
    def app(self):
        return self.server.app

    def _token_pruefen(self, erlaubt_import_token=False):
        token = self.headers.get('X-Review-Token', '')
        if token and token.isascii() and secrets.compare_digest(token, self.app.token):
            return True
        if erlaubt_import_token:
            import_token = (env('IMPORT_TOKEN', '') or '').strip()
            if import_token:
                cand = (self.headers.get('X-Import-Token') or '').strip()
                if not cand:
                    auth = (self.headers.get('Authorization') or '').strip()
                    if auth.lower().startswith('bearer '):
                        cand = auth[7:].strip()
                if cand and cand.isascii() and import_token.isascii() and secrets.compare_digest(cand, import_token):
                    return True
        return False

    def do_GET(self):
        try:
            pfad, q = self.route()
            if pfad == '/':
                prefix = getattr(self.server, 'base_path', '')
                raw, etag = self.app.html_laden(prefix)
                self.antwort(200, raw, 'text/html; charset=utf-8', etag=etag, cache_control='no-cache')
            elif pfad == '/api/bibliothek':
                # Konsistenter SQLite-Snapshot für den Mac-Worker, auch während Reviews.
                with self.app.stimmen.db() as db:
                    daten = db.serialize()
                self.antwort(200, daten, 'application/vnd.sqlite3')
            elif pfad == '/api/aufnahmen':
                aufnahmen = self.app.kategorien.beschriften(self.app.aufnahmen(q.get('neu') == ['1']))
                self.antwort(200, {'aufnahmen': aufnahmen, 'token': self.app.token})
            elif pfad == '/api/suche':
                g = lambda k: (q.get(k) or [''])[0].strip() or None
                self.antwort(200, self.app.suchen(g('q'), kategorie=g('kategorie'), person=g('person'),
                                                  von=g('von'), bis=g('bis'), limit=int(g('limit') or 20)))
            elif pfad == '/api/volltext':
                name = q['name'][0]
                eintrag = next((r for r in self.app.kategorien.beschriften(self.app.aufnahmen()) if r['name'] == name), None)
                if not eintrag:
                    raise ValueError('Aufnahme nicht gefunden.')
                v = self.app.volltext(eintrag)
                self.antwort(200, {**v, 'name': name, 'titel': eintrag.get('titel'), 'aufgenommen': eintrag.get('aufgenommen'),
                                   'kategorie': eintrag.get('kategorie'),
                                   'zusammenfassung': (self.app.zusammenfassungen.lesen(name, v['text']) or {}).get('text')})
            elif pfad == '/api/personen':
                self.antwort(200, self.app.personen())
            elif pfad == '/api/orte':
                self.antwort(200, self.app.kategorien.uebersicht(self.app.aufnahmen()))
            elif pfad == '/api/standort-jetzt':
                try:
                    self.antwort(200, self.app.kategorien.jetzt())
                except (OSError, urllib.error.URLError) as e:
                    self.antwort(400, {'error': f'Home Assistant nicht erreichbar ({e}).'})
            elif pfad == '/api/wortzeiten':
                name = q['name'][0]
                pfad_audio = self.app.audio_pfad(name)
                self.antwort(200, self.app.wortzeiten.status(name, self.app.wortzeiten.basis(pfad_audio)))
            elif pfad == '/api/moss':
                self.antwort(200, self.app.moss.statistik())
            elif pfad == '/api/moss-fassung':
                state = self.app.moss.lesen(q['name'][0], self.app.audio_pfad(q['name'][0])).get(q['anbieter'][0], {})
                self.antwort(200, {'status': state.get('status', 'fehlt'), 'daten': state.get('daten')})
            elif pfad == '/api/neutranskription':
                self.antwort(200, self.app.neu.statistik())
            elif pfad == '/api/dashboard':
                self.antwort(200, self.app.dashboard())
            elif pfad == '/api/schnellzuordnung':
                limit = int(q.get('limit', ['50'])[0])
                modus = q.get('filter', ['alle'])[0]
                self.antwort(200, self.app.schnellzuordnung(limit=limit, modus=modus))
            elif pfad == '/api/erkennung':
                fenster = max(3, min(50, int(q.get('fenster', ['10'])[0])))
                self.antwort(200, self.app.stimmen.erkennung_statistik(fenster=fenster))
            elif pfad == '/api/honcho':
                self.antwort(200, self.app.honcho_uebersicht())
            elif pfad == '/api/import':
                importe = [r for r in self.app.aufnahmen() if r.get('quelle')]
                self.antwort(200, {
                    'importe': importe,
                    'audio_formate': sorted(IMPORT_ENDUNGEN),
                    'transkript_formate': ['.json', '.srt', '.vtt', '.txt', '.md'],
                    'import_token_aktiv': bool((env('IMPORT_TOKEN', '') or '').strip()),
                })
            elif pfad == '/api/lesefassung':
                d = self.app.detail(q['name'][0])
                self.antwort(200, {'lesefassung': self.app.lesefassungen.lesen(d['name'], lesequelle(d))})
            elif pfad == '/api/zusammenfassung':
                d = self.app.detail(q['name'][0])
                self.antwort(200, {'zusammenfassung': self.app.zusammenfassungen.lesen(d['name'], self.app.zusammenfassung_text(d))})
            elif pfad == '/api/audio-status':
                datei = self.app.audio_pfad(q['name'][0])
                bereinigt = q.get('bereinigt') == ['1']
                state = self.app.hoerfassungen.status(datei, bereinigt)
                if state['status'] != 'fehler' or q.get('neu') == ['1']:
                    state = self.app.hoerfassungen.anfordern(datei, bereinigt=bereinigt)
                self.antwort(200, state)
            elif pfad == '/api/audio':
                self.audio(q['name'][0], kompakt=q.get('kompakt') == ['1'], bereinigt=q.get('bereinigt') == ['1'], moss_asr=q.get('moss_asr') == ['1'])
            elif pfad == '/api/aufnahme':
                name = q['name'][0]
                if q.get('kompakt') == ['1']:
                    seite = int(q.get('seite', ['0'])[0])
                    limit = int(q.get('limit', ['40'])[0])
                    focus = int(q['focus'][0]) if 'focus' in q and q['focus'][0] != '' else None
                    self.antwort(200, self.app.detail_kompakt(name, seite=seite, limit=limit, focus_segment=focus))
                else:
                    self.antwort(200, self.app.detail(name))
            elif pfad == '/api/ausschnitt':
                name = q['name'][0]
                start, ende = zeitwert(q['start'][0]), zeitwert(q['ende'][0])
                moss = q.get('moss') == ['1']
                daten, typ = self.app.clip_ausschnitt(name, start, ende, moss=moss)
                self.antwort(200, daten, typ, cache_control='private, max-age=3600')
            elif pfad == '/api/clip':
                name, speaker = q['name'][0], q['sprecher'][0]
                d = self.app.detail(name)
                sp = next(s for s in d['sprecher'] if s['id'] == speaker)
                clip = sp['clips'][int(q.get('clip', ['0'])[0])]
                start, dauer = clip['start'], min(clip['end']-clip['start'], 15)
                eintrag = self.app.index[name]
                if not eintrag.get('audio'):
                    raise ValueError('Diese Aufnahme enthält keine Audiodatei.')
                self.antwort(200, self.app.clip(eintrag['audio'], start, dauer), 'audio/wav')
            else:
                self.antwort(404, {'error': 'Nicht gefunden.'})
        except (ValueError, KeyError, IndexError, StopIteration) as e:
            self.antwort(400, {'error': str(e) or 'Ungültige Auswahl.'})
        except Exception as e:
            self.log_error('%s', e)
            self.antwort(502, {'error': 'Daten konnten nicht geladen werden. Share-Verbindung und ffmpeg prüfen.'})

    def audio(self, name, kompakt=False, bereinigt=False, moss_asr=False):
        eintrag = next((r for r in self.app.aufnahmen() if r['name'] == name), None)
        if not eintrag:
            raise ValueError('Aufnahme nicht gefunden.')
        datei = eintrag.get('audio')
        if not datei:
            raise ValueError('Diese Aufnahme enthält keine Audiodatei.')
        lokal = self.app._lokaler_audiopfad(datei)
        if not lokal:
            self.send_response(302)
            self.send_header('Location', self.app.quelle.share + '/audio/' + urllib.parse.quote(datei, safe=''))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if moss_asr:
            lokal = self.app.moss.audio / (self.app.moss.basis(lokal)+'.flac')
            if not lokal.is_file():
                return self.antwort(503, {'error': 'MossFormer2 wird vorbereitet.'})
            datei = lokal.name
        if kompakt:
            ziel = self.app.hoerfassungen.ziel(lokal, bereinigt)
            if not ziel.is_file():
                self.app.hoerfassungen.anfordern(lokal, bereinigt=bereinigt)
                return self.antwort(503, {'error': 'Hörfassung wird vorbereitet.'})
            lokal, datei = ziel, ziel.name
        groesse = lokal.stat().st_size
        start, ende, status = 0, groesse-1, 200
        range_header = self.headers.get('Range')
        if range_header:
            match = re.fullmatch(r'bytes=(\d*)-(\d*)', range_header.strip())
            if not match or not any(match.groups()):
                return self.audio_range_fehler(groesse)
            a, b = match.groups()
            if a:
                start, ende = int(a), min(int(b), ende) if b else ende
            else:
                start = max(0, groesse-int(b))
            if not 0 <= start <= ende < groesse:
                return self.audio_range_fehler(groesse)
            status = 206
        self.send_response(status)
        self.send_header('Content-Type', mimetypes.guess_type(datei)[0] or 'application/octet-stream')
        self.send_header('Accept-Ranges', 'bytes')
        if kompakt:
            self.send_header('Cache-Control', 'private, max-age=86400, immutable')
        self.send_header('Content-Length', str(max(0, ende-start+1)))
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{ende}/{groesse}')
        self.end_headers()
        try:
            with lokal.open('rb') as audio:
                audio.seek(start)
                rest = ende-start+1
                while rest > 0:
                    block = audio.read(min(rest, 65536))
                    if not block:
                        break
                    self.wfile.write(block)
                    rest -= len(block)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def audio_range_fehler(self, groesse):
        self.send_response(416)
        self.send_header('Content-Range', f'bytes */{groesse}')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _handle_import(self):
        ct = self.headers.get('Content-Type', '')
        laenge = int(self.headers.get('Content-Length', 0))
        with tempfile.TemporaryDirectory(prefix='keepsaid-imp-') as tmp:
            audio_pfad = None
            audio_dateiname = ''
            transkript_text = ''
            transkript_dateiname = ''
            titel = ''
            aufgenommen = ''
            quelle = 'import'
            auto_transkribieren = True
            if ct.lower().startswith('multipart/form-data'):
                felder, dateien = parse_multipart_stream(self.rfile, ct, laenge, tmp)
                titel = felder.get('titel', '')
                aufgenommen = felder.get('aufgenommen', '')
                quelle = felder.get('quelle', 'import') or 'import'
                transkript_text = felder.get('transkript_text', '')
                auto_transkribieren = felder.get('auto_transkribieren', '1') not in ('0', 'false', 'False')
                if 'audio' in dateien:
                    audio_pfad = dateien['audio']['pfad']
                    audio_dateiname = dateien['audio']['dateiname']
                if 'transkript' in dateien:
                    transkript_dateiname = dateien['transkript']['dateiname']
                    transkript_text = dateien['transkript']['pfad'].read_text(encoding='utf-8', errors='replace')
            else:
                if not 0 < laenge <= 20 * 1024 * 1024:
                    raise ValueError('Ungültige Anfragegröße.')
                data = json.loads(self.rfile.read(laenge))
                titel = data.get('titel', '')
                aufgenommen = data.get('aufgenommen', '')
                quelle = data.get('quelle', 'import') or 'import'
                transkript_text = data.get('transkript', '')
                if isinstance(transkript_text, (dict, list)):
                    transkript_text = json.dumps(transkript_text, ensure_ascii=False)
                transkript_dateiname = data.get('transkript_dateiname', 'import.json' if isinstance(data.get('transkript'), (dict, list)) else 'import.txt')
                auto_transkribieren = bool(data.get('auto_transkribieren', True))
            vorhanden = {r['name'] for r in self.app.aufnahmen()}
            ergebnis = self.app.importe.importieren(
                titel=titel,
                aufgenommen=aufgenommen,
                quelle=quelle,
                audio_pfad=audio_pfad,
                audio_dateiname=audio_dateiname,
                transkript_text=transkript_text,
                transkript_dateiname=transkript_dateiname,
                vorhanden=vorhanden,
            )
        # Erkannte Sprechernamen direkt als manuelle Zuordnung speichern.
        for sid, sp_name in ergebnis.get('sprecher_namen', {}).items():
            try:
                self.app.stimmen.manuell_benennen(ergebnis['name'], sid, 'import', sp_name)
            except ValueError:
                pass
        self.app.aufnahmen(neu=True)
        # Bei reinem Audio-Import direkt Hörfassung und Transkription (ohne MossFormer2) anstoßen.
        if ergebnis['hat_audio'] and ergebnis['audio_pfad']:
            pfad = Path(ergebnis['audio_pfad'])
            self.app.hoerfassungen.anfordern(pfad, prioritaet=0, bereinigt=False)
            if auto_transkribieren and ergebnis['segmente'] == 0:
                self.app.moss.setze_moss_aktiv(ergebnis['name'], False)
                self.app.moss.roh_einreihen(ergebnis['name'], pfad, ergebnis.get('dauer'))
        return self.antwort(201, {'importiert': ergebnis, 'aufnahme': self.app.detail(ergebnis['name'])})

    def do_POST(self):
        pfad, _ = self.route()
        erlaubte = {
            '/api/lesefassung', '/api/moss', '/api/moss-modus', '/api/review',
            '/api/schnellzuordnung', '/api/neutranskription', '/api/neu-lokal',
            '/api/text-zurueck', '/api/textblock', '/api/text', '/api/aufteilung',
            '/api/zusammenfassung', '/api/titel', '/api/wortzeiten',
            '/api/honcho/config', '/api/honcho/test', '/api/honcho/sync',
            '/api/import', '/api/person-umbenennen', '/api/regel', '/api/regel-loeschen', '/api/kategorie', '/api/ha-sync',
        }
        if pfad not in erlaubte:
            return self.antwort(404, {'error': 'Nicht gefunden.'})
        if not self._token_pruefen(erlaubt_import_token=(pfad == '/api/import')):
            return self.antwort(403, {'error': 'Bitte die Seite neu laden.'})
        try:
            if pfad == '/api/import':
                return self._handle_import()
            laenge = int(self.headers.get('Content-Length', 0))
            if not 0 < laenge <= (16000000 if pfad in {'/api/neu-lokal', '/api/moss'} else 1000000):
                raise ValueError('Ungültige Anfragegröße.')
            data = json.loads(self.rfile.read(laenge))
            def detail_antwort(rec_name, extra=None):
                if data.get('kompakt'):
                    return self.app.detail_kompakt(rec_name, seite=int(data.get('seite') or 0), limit=int(data.get('limit') or 40), extra=extra)
                res = self.app.detail(rec_name)
                if extra:
                    res = {**res, **extra}
                return res
            if pfad in {'/api/regel', '/api/regel-loeschen', '/api/ha-sync'}:
                if pfad == '/api/regel':
                    self.app.kategorien.regel_speichern(data)
                elif pfad == '/api/regel-loeschen':
                    self.app.kategorien.regel_loeschen(data['id'])
                else:
                    try:
                        self.app.kategorien.ha_sync()
                    except (OSError, urllib.error.URLError) as e:
                        raise ValueError(f'Home Assistant nicht erreichbar ({e}).')
                return self.antwort(200, self.app.kategorien.uebersicht(self.app.aufnahmen()))
            if pfad == '/api/kategorie':
                name = data['aufnahme']
                eintrag = next((r for r in self.app.aufnahmen() if r['name'] == name), None)
                if not eintrag:
                    raise ValueError('Aufnahme nicht gefunden.')
                self.app.kategorien.setzen(name, data.get('kategorie'))
                return self.antwort(200, self.app.kategorien.beschriften([eintrag])[0])
            if pfad == '/api/moss':
                if data.get('aktion') == 'holen':
                    return self.antwort(200, {'jobs': self.app.moss.jobs(self.app.aufnahmen(), self.app.audio_pfad)})
                self.app.moss.speichern(data, self.app.audio_pfad(data['name']))
                return self.antwort(200, {'ok': True})
            if pfad == '/api/moss-modus':
                self.app.moss_modus_setzen(
                    data['aufnahme'],
                    aktiv=bool(data.get('aktiv')),
                    neu_transkribieren=data.get('neu_transkribieren', True),
                    erzwingen=bool(data.get('erzwingen', False)),
                )
                return self.antwort(200, detail_antwort(data['aufnahme']))
            if pfad == '/api/honcho/config':
                return self.antwort(200, {'config': self.app.honcho.config_speichern(data)})
            if pfad == '/api/honcho/test':
                return self.antwort(200, self.app.honcho.verbindung_testen())
            if pfad == '/api/honcho/sync':
                def summary_fuer(d):
                    return self.app.zusammenfassungen.lesen(d['name'], self.app.zusammenfassung_text(d))
                if data.get('aufnahme') and data.get('sofort', True) and not data.get('aufnahmen'):
                    d = self.app.detail(data['aufnahme'])
                    res = self.app.honcho.aufnahme_synchronisieren(
                        d, summary_fuer(d), erzwingen=bool(data.get('erzwingen', False)),
                    )
                    return self.antwort(200, res)
                namen = data.get('aufnahmen') or ([data['aufnahme']] if data.get('aufnahme') else [])
                status = self.app.honcho.starte_batch(
                    namen, self.app.detail, summary_fuer, erzwingen=bool(data.get('erzwingen', False)),
                )
                return self.antwort(202, status)
            if pfad == '/api/schnellzuordnung':
                aktion = data.get('aktion', 'bestaetigen')
                name, speaker = data['aufnahme'], data['sprecher']
                eintrag = next((r for r in self.app.aufnahmen() if r['name'] == name), None)
                if not eintrag:
                    raise ValueError('Aufnahme nicht gefunden.')
                p = self.app.quelle.json('stimmprofile', name + '.stimmen.json')
                modell = p['modell']
                sp_info = p.get('sprecher', {}).get(speaker)
                if sp_info is None:
                    d = self.app.detail(name)
                    if not any(s['id'] == speaker for s in d['sprecher']):
                        raise ValueError('Sprecher nicht gefunden.')
                    sp_info = {}
                if aktion in ('mehrere', 'keine'):
                    self.app.stimmen.als_mehrere_markieren(name, speaker, modell, art=aktion)
                    return self.antwort(200, {'ok': True, 'aktion': aktion, 'aufnahme': name, 'sprecher': speaker})
                if aktion == 'zurueck':
                    if data.get('vorher_aktion') in ('mehrere', 'keine'):
                        self.app.stimmen.mehrere_aufheben(name, speaker, modell)
                    else:
                        self.app.stimmen.entfernen(name, speaker, modell)
                    return self.antwort(200, {'ok': True, 'aktion': 'zurueck', 'aufnahme': name, 'sprecher': speaker})
                neuer_name = self.app.stimmen.naechster_unbekannt() if aktion == 'unbekannt' else data.get('name')
                gesperrt = self.app.stimmen.lernsperren(name, modell)
                lernbar = bool(sp_info.get('vektor')) and speaker not in gesperrt
                if not lernbar:
                    self.app.stimmen.manuell_benennen(name, speaker, modell, neuer_name)
                else:
                    self.app.stimmen.bestaetigen(name, speaker, modell, neuer_name, sp_info['vektor'])
                return self.antwort(200, {'ok': True, 'aktion': 'bestaetigen', 'aufnahme': name, 'sprecher': speaker, 'name': neuer_name.strip()})
            if pfad == '/api/person-umbenennen':
                anzahl = self.app.stimmen.umbenennen(data.get('alt'), data.get('neu'),
                                                     zusammenfuehren=bool(data.get('zusammenfuehren')))
                return self.antwort(200, {'ok': True, 'geaendert': anzahl, 'namen': self.app.stimmen.namen()})
            if pfad == '/api/neu-lokal':
                if data.get('aktion') == 'holen':
                    return self.antwort(200, {'job': self.app.neu.lokal_uebernehmen()})
                self.app.neu.lokal_ergebnis(data)
                return self.antwort(200, {'ok': True})
            if pfad == '/api/neutranskription':
                return self.antwort(202, self.app.neu_alle())
            if pfad == '/api/wortzeiten':
                name = data['aufnahme']
                return self.antwort(202, self.app.wortzeiten.starten(name, self.app.audio_pfad(name)))
            if pfad == '/api/lesefassung':
                d = self.app.detail(data['aufnahme'])
                return self.antwort(202, {'lesefassung': self.app.lesefassungen.starten(d['name'], lesequelle(d))})
            if pfad == '/api/zusammenfassung':
                d = self.app.detail(data['aufnahme'])
                return self.antwort(200, {'zusammenfassung': self.app.zusammenfassungen.erstellen(d['name'], self.app.zusammenfassung_text(d))})
            if pfad == '/api/titel':
                return self.antwort(200, self.app.titel_setzen(data['aufnahme'], data.get('titel')))
            if pfad == '/api/aufteilung':
                self.app.aufteilen(data)
                return self.antwort(200, detail_antwort(data['aufnahme']))
            if pfad == '/api/text-zurueck':
                with self.app.lock:
                    undo = self.app.text_undo.get(data['token'])
                if not undo or undo['name'] != data['aufnahme']:
                    raise ValueError('Diese Rücknahme ist nicht mehr verfügbar.')
                with self.app.text_lock:
                    self.app.stimmen.texte_speichern(undo['name'], undo['transkript'], undo['texte'], undo['erwartet'])
                with self.app.lock:
                    self.app.text_undo.pop(data['token'], None)
                return self.antwort(200, detail_antwort(undo['name']))
            if pfad == '/api/textblock':
                name = data['aufnahme']
                # Prüfen und Speichern gegen denselben Snapshot (Fassung und Transkriptdatei).
                with self.app.text_lock:
                    d = self.app.detail(name)
                    block = next((b for b in d['bloecke'] if b['id'] == data['block']), None)
                    if not block or data.get('version') != block['version'] or data.get('vorher') != block['text']:
                        return self.antwort(409, {'error': 'Text oder Sprecher wurde inzwischen geändert. Bitte die Aufnahme neu öffnen.'})
                    texte = text_verteilen(block, data['text'], d['transkript'])
                    self.app.stimmen.texte_speichern(name, d['transkript_datei'], texte,
                        {i: s['text'] for i, s in enumerate(d['transkript'])})
                token = secrets.token_urlsafe(24)
                with self.app.lock:
                    self.app.text_undo[token] = {'name': name, 'transkript': d['transkript_datei'],
                        'texte': [(i, original, d['transkript'][i]['text']) for i, original, text in texte],
                        'erwartet': {i: text for i, original, text in texte}}
                    while len(self.app.text_undo) > 100:
                        self.app.text_undo.pop(next(iter(self.app.text_undo)))
                return self.antwort(200, detail_antwort(name, extra={'text_undo': token}))
            if pfad == '/api/text':
                name = data['aufnahme']
                text = data['text']
                if not isinstance(text, str) or len(text) > 20000:
                    raise ValueError('Text darf höchstens 20.000 Zeichen enthalten.')
                with self.app.text_lock:
                    d = self.app.detail(name)
                    segment = data['segment']
                    if type(segment) is not int or not 0 <= segment < len(d['transkript']):
                        raise ValueError('Textabschnitt nicht gefunden.')
                    # `vorher` wird in derselben Schreibtransaktion geprüft (Konflikt -> 409).
                    self.app.stimmen.texte_speichern(name, d['transkript_datei'],
                        [(segment, d['transkript'][segment]['original'], text)], {segment: data.get('vorher')})
                return self.antwort(200, detail_antwort(name))
            name, speaker = data['aufnahme'], data['sprecher']
            # Niemals vom Browser angelieferte Vektoren als Referenzen übernehmen.
            d = self.app.detail(name)
            sp = next((s for s in d['sprecher'] if s['id'] == speaker), None)
            if not sp:
                raise ValueError('Sprecher nicht gefunden.')
            aktion = data.get('aktion')
            if aktion == 'keine':
                self.app.stimmen.als_mehrere_markieren(name, speaker, d['modell'], art='keine')
                return self.antwort(200, detail_antwort(name))
            if aktion == 'keine_aufheben':
                self.app.stimmen.mehrere_aufheben(name, speaker, d['modell'])
                return self.antwort(200, detail_antwort(name))
            if aktion == 'unbekannt':
                data['name'] = self.app.stimmen.naechster_unbekannt()
                data['block'] = None  # gilt für die ganze Stimme
            neuer_name = data.get('name')
            if (data.get('aktion') != 'entfernen' and data.get('block') is not None and sp['name']
                    and isinstance(neuer_name, str) and neuer_name.strip()
                    and neuer_name.strip().casefold() != sp['name'].strip().casefold()):
                # Bereits benannte Stimme: nur diesen Abschnitt umhängen, damit
                # vorher bestätigte Abschnitte derselben Stimme ihren Namen behalten.
                self.app.abschnitt_benennen(d, speaker, data['block'], neuer_name)
                return self.antwort(200, detail_antwort(name, extra={'nur_abschnitt': True}))
            if data.get('aktion') == 'entfernen':
                self.app.stimmen.entfernen(name, speaker, d['modell'])
            elif not sp['lernbar']:
                self.app.stimmen.manuell_benennen(name, speaker, d['modell'], data['name'])
            else:
                p = self.app.quelle.json('stimmprofile', name + '.stimmen.json')
                self.app.stimmen.bestaetigen(name, speaker, d['modell'], data['name'], p['sprecher'][speaker]['vektor'])
            self.antwort(200, detail_antwort(name))
        except Konflikt as e:
            self.antwort(409, {'error': str(e)})
        except (ValueError, KeyError, TypeError) as e:
            self.antwort(400, {'error': str(e)})
        except RuntimeError as e:
            self.antwort(502, {'error': str(e)})
        except Exception as e:
            self.log_error('%s', e)
            self.antwort(502, {'error': 'Speichern fehlgeschlagen. Bitte erneut versuchen.'})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--base-path', default='', help='URL-Präfix hinter dem Reverse-Proxy, z.B. /review')
    ap.add_argument('--referenzen', help='JSON-Datei mit bekannten Stimmreferenzen')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--share', default=env('SHARE_URL', DEFAULT_SHARE))
    ap.add_argument('--daten', help='Lokales Verzeichnis mit audio/, transkripte/, stimmprofile/ statt Share')
    ap.add_argument('--db', help='Alternative SQLite-Datei')
    ap.add_argument('--neu-alle', action='store_true', help='Alle Aufnahmen mit Rauschfilter neu transkribieren, kurze zuerst')
    ap.add_argument('--nachholen', action='store_true', help='Fehlende Zusammenfassungen und Titel nachholen und beenden')
    ap.add_argument('--dry-run', action='store_true', help='Nur anzeigen, was --nachholen verarbeiten würde (ohne API-Aufrufe)')
    ap.add_argument('--limit', type=int, default=None, help='Maximale Anzahl zu verarbeitender Aufnahmen bei --nachholen')
    ap.add_argument('--seit', help='Bei --nachholen nur Aufnahmen ab diesem Datum (JJJJ-MM-TT)')
    ap.add_argument('--pause', type=float, default=2.0, help='Pause in Sekunden zwischen API-Aufrufen bei --nachholen (Standard: 2.0)')
    args = ap.parse_args()
    lade_env()
    if args.nachholen:
        app = Anwendung(Quelle(args.share, args.daten), Stimmen(args.db, args.referenzen))
        stop = threading.Event()
        alter_handler = None
        ist_hauptthread = threading.current_thread() is threading.main_thread()
        if ist_hauptthread:
            def _abbrechen(_sig, _frame):
                if stop.is_set():
                    raise KeyboardInterrupt
                stop.set()
                print('\nAbbruch angefordert – stoppe nach aktuellem Schritt…', flush=True)
            alter_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _abbrechen)
        def _ausgabe(e):
            if e.get('fehler'):
                print(f"[FEHLER] {e['name']}: {e['fehler']}", flush=True)
            elif e['zusammenfassung'] == 'neu' or e['titel'] == 'neu':
                tag = 'DRY-RUN' if args.dry_run else 'OK'
                titel_info = f" → {e['neuer_titel']}" if e.get('neuer_titel') else ''
                print(f"[{tag}] {e['name']}: Zusammenfassung={e['zusammenfassung']}, Titel={e['titel']}{titel_info}", flush=True)
        try:
            ergebnis = app.nachholen(
                limit=args.limit,
                seit=args.seit,
                dry_run=args.dry_run,
                pause=args.pause,
                stop=stop,
                fortschritt=_ausgabe,
            )
            print(
                f"Fertig: {ergebnis['verarbeitet']} verarbeitet, "
                f"{ergebnis['uebersprungen']} übersprungen, "
                f"{ergebnis['fehler']} Fehler.",
                flush=True,
            )
        except KeyboardInterrupt:
            print('\nAbgebrochen.', flush=True)
        finally:
            if ist_hauptthread and alter_handler is not None:
                signal.signal(signal.SIGINT, alter_handler)
        return
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.daemon_threads = True
    prefix = args.base_path.rstrip('/')
    if prefix and (not prefix.startswith('/') or any(c not in '/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in prefix)):
        ap.error('Ungültiger URL-Präfix.')
    server.base_path = prefix
    server.app = Anwendung(Quelle(args.share, args.daten), Stimmen(args.db, args.referenzen))
    server.app.moss.roh_starten()
    if server.app.kategorien.ha.konfiguriert:
        threading.Thread(target=server.app.kategorien.sync_schleife, daemon=True, name='ha-standorte').start()
    if args.daten:
        if env('MOSS', '0') != '1':
            if args.neu_alle:
                server.app.neu_alle()
            else:
                server.app.neu.starten()
        else:
            for r in server.app.aufnahmen():
                if not r.get('hat_audio', True):
                    continue
                server.app.moss.einreihen(r['name'], server.app.audio_pfad(r['name']), r.get('dauer') or 0)
        threading.Thread(target=server.app.audio_automatisch, daemon=True, name='audio-alle').start()
        threading.Thread(target=server.app.dashboard, daemon=True, name='dashboard-warmup').start()
    if args.daten and env('AUTO_WORTZEITEN', '1') == '1':
        threading.Thread(target=server.app.wortzeiten_automatisch, daemon=True, name='wortzeiten-alle').start()
    if args.daten and env('AUTO_ZUSAMMENFASSUNG', '1') == '1' and os.environ.get('GROQ_API_KEY'):
        threading.Thread(target=server.app.zusammenfassungen_automatisch, daemon=True, name='zusammenfassungen-auto').start()
    print(f'Stimmen prüfen: http://localhost:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
