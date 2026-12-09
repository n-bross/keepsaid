import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import review_server
from review_server import Anwendung, Handler, Quelle
from stimmen import Stimmen
from titel import Titel, titel_aus_zusammenfassung
from zusammenfassung import Zusammenfassungen


def _groq_json(text):
    return io.BytesIO(json.dumps({
        'choices': [{'message': {'content': text}, 'finish_reason': 'stop'}]
    }).encode())


def _http_error(code, headers=None):
    return urllib.error.HTTPError(
        'https://api.groq.com/openai/v1/chat/completions',
        code,
        f'HTTP {code}',
        headers or {},
        io.BytesIO(b'{}'),
    )


class TitelMigrationUndMethodenTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_pfad = Path(tmp.name) / 'titel.sqlite3'

    def test_migration_alter_zweispaltige_db_idempotent(self):
        with closing(sqlite3.connect(self.db_pfad)) as db, db:
            db.execute('CREATE TABLE titel (aufnahme TEXT PRIMARY KEY, titel TEXT NOT NULL)')
            db.execute("INSERT INTO titel VALUES ('alt_1', 'Alter KI Titel')")

        store = Titel(self.db_pfad)
        # Zweiter Aufruf muss idempotent sein.
        store2 = Titel(self.db_pfad)
        self.assertEqual(store2.alle(), {'alt_1': 'Alter KI Titel'})
        self.assertEqual(
            store.eintraege(),
            {'alt_1': {'titel': 'Alter KI Titel', 'quelle': 'ki', 'basis': None}},
        )

    def test_manueller_titel_wird_nie_automatisch_ueberschrieben(self):
        store = Titel(self.db_pfad)
        store.speichern('a', 'Erster KI Titel')
        self.assertTrue(store.automatisch_setzen('a', 'Titel aus Zusammenfassung', 'zusammenfassung', 'hash1'))
        self.assertEqual(store.eintraege()['a'], {
            'titel': 'Titel aus Zusammenfassung',
            'quelle': 'zusammenfassung',
            'basis': 'hash1',
        })

        self.assertEqual(store.manuell_setzen('a', '  Mein eigener Titel  '), 'Mein eigener Titel')
        self.assertEqual(store.eintraege()['a']['quelle'], 'manuell')

        # automatisches Setzen darf manuell niemals überschreiben
        self.assertFalse(store.automatisch_setzen('a', 'Neuer KI Titel', 'zusammenfassung', 'hash2'))
        self.assertEqual(store.eintraege()['a']['titel'], 'Mein eigener Titel')
        self.assertEqual(store.eintraege()['a']['quelle'], 'manuell')

        # Validierung 1-150 Zeichen
        for ungueltig in ['', '   ', 'x' * 151, None, 42]:
            with self.subTest(ungueltig=ungueltig), self.assertRaises(ValueError):
                store.manuell_setzen('a', ungueltig)

        # manuell_entfernen löscht manuelle Zeile, aber keine automatische Zeile
        self.assertTrue(store.manuell_entfernen('a'))
        self.assertNotIn('a', store.eintraege())
        self.assertTrue(store.automatisch_setzen('a', 'Wieder automatisch', 'zusammenfassung', 'hash2'))
        self.assertFalse(store.manuell_entfernen('a'))
        self.assertEqual(store.eintraege()['a']['titel'], 'Wieder automatisch')

    def test_titel_aus_zusammenfassung_bereinigung_und_modell(self):
        roh = '<think>überlege...</think>\n"Titel: Planung der Quartalsziele im Team"\nZweite Zeile'
        with patch.dict(os.environ, {'GROQ_TITEL_MODELL': 'test/titel-modell'}), \
             patch('titel.urllib.request.urlopen', return_value=_groq_json(roh)) as urlopen:
            res = titel_aus_zusammenfassung('Das Team plant die Quartalsziele.', 'gsk_test')
        self.assertEqual(res, 'Planung der Quartalsziele im Team')
        body = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(body['model'], 'test/titel-modell')
        self.assertIn('Quartalsziele', body['messages'][1]['content'])


class ZusammenfassungRetryTest(unittest.TestCase):
    def test_429_retry_respektiert_retry_after(self):
        with patch('zusammenfassung.time.sleep') as sleep, \
             patch('zusammenfassung.urllib.request.urlopen', side_effect=[
                 _http_error(429, {'Retry-After': '3.5'}),
                 _groq_json('Kurze Zusammenfassung.'),
             ]):
            res = Zusammenfassungen.anfragen('Gesprächstext', 'gsk_test')
        self.assertEqual(res, 'Kurze Zusammenfassung.')
        sleep.assert_called_once_with(3.5)

    def test_5xx_und_netz_maximal_drei_wiederholungen(self):
        with patch('zusammenfassung.time.sleep') as sleep, \
             patch('zusammenfassung.urllib.request.urlopen', side_effect=_http_error(503)) as urlopen:
            with self.assertRaises(ValueError):
                Zusammenfassungen.anfragen('Text', 'gsk_test')
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

        with patch('zusammenfassung.time.sleep') as sleep, \
             patch('zusammenfassung.urllib.request.urlopen', side_effect=[
                 urllib.error.URLError('offline'),
                 _groq_json('Nach Netzproblem erfolgreich.'),
             ]):
            self.assertEqual(Zusammenfassungen.anfragen('Text', 'gsk_test'), 'Nach Netzproblem erfolgreich.')
        self.assertEqual(sleep.call_count, 1)

    def test_401_und_403_scheitern_sofort_ohne_retry(self):
        for code in (401, 403):
            with self.subTest(code=code), \
                 patch('zusammenfassung.time.sleep') as sleep, \
                 patch('zusammenfassung.urllib.request.urlopen', side_effect=_http_error(code)) as urlopen:
                with self.assertRaisesRegex(ValueError, 'API-Schlüssel'):
                    Zusammenfassungen.anfragen('Text', 'gsk_bad')
            self.assertEqual(urlopen.call_count, 1)
            sleep.assert_not_called()


class AutoZusammenfassungServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for folder in ['audio', 'transkripte', 'stimmprofile']:
            (self.root / folder).mkdir()
        self.stimmen = Stimmen(self.root / 'stimmen.sqlite3', self.root / 'leer.json')
        self.app = Anwendung(Quelle('', self.root), self.stimmen)

    def _aufnahme_anlegen(self, name, text='Wir besprechen den Projektplan für Mai.',
                          meta=None, transkript_titel=None, segmente=None):
        (self.root / 'audio' / f'{name}.wav').touch()
        if meta is not None:
            (self.root / 'audio' / f'{name}.json').write_text(json.dumps(meta))
        if segmente is None:
            segmente = [{'start': 0, 'end': 10, 'speaker': 's1', 'text': text}] if text is not None else []
        transkript = {
            'segments': segmente,
            'sprecher_segmente': [{'start': 0, 'end': 10, 'speaker': 's1'}] if segmente else [],
        }
        if transkript_titel is not None:
            transkript['titel'] = transkript_titel
        (self.root / 'transkripte' / f'{name}.gruendlich.json').write_text(json.dumps(transkript))
        (self.root / 'stimmprofile' / f'{name}.stimmen.json').write_text(json.dumps({
            'modell': 'm',
            'sprecher': {'s1': {'vektor': [1, 0]}},
        }))

    def test_rangfolge_und_titel_quelle_in_aufnahmen_und_detail(self):
        self._aufnahme_anlegen('2026-01-01_10-00', meta={'title': 'Soundcore Notiz'})
        self._aufnahme_anlegen('2026-01-02_10-00', transkript_titel='Transkript KI Titel')
        self._aufnahme_anlegen('2026-01-03_10-00_wochenrunde')
        self._aufnahme_anlegen('2026-01-04_10-00', meta={'title': 'Soundcore Alt'})
        self.app.titel.manuell_setzen('2026-01-04_10-00', 'Manuell ueberschrieben')
        self._aufnahme_anlegen('2026-01-05_10-00')
        self.app.titel.automatisch_setzen('2026-01-05_10-00', 'Aus Zusammenfassung', 'zusammenfassung', 'abc')

        index = {r['name']: r for r in self.app.aufnahmen(neu=True)}
        self.assertEqual((index['2026-01-04_10-00']['titel'], index['2026-01-04_10-00']['titel_quelle']),
                         ('Manuell ueberschrieben', 'manuell'))
        self.assertEqual((index['2026-01-01_10-00']['titel'], index['2026-01-01_10-00']['titel_quelle']),
                         ('Soundcore Notiz', 'soundcore'))
        self.assertEqual((index['2026-01-05_10-00']['titel'], index['2026-01-05_10-00']['titel_quelle']),
                         ('Aus Zusammenfassung', 'zusammenfassung'))
        self.assertEqual((index['2026-01-02_10-00']['titel'], index['2026-01-02_10-00']['titel_quelle']),
                         ('Transkript KI Titel', 'ki'))
        self.assertEqual((index['2026-01-03_10-00_wochenrunde']['titel'], index['2026-01-03_10-00_wochenrunde']['titel_quelle']),
                         ('wochenrunde', 'datei'))

        self.assertEqual(self.app.detail('2026-01-05_10-00')['titel_quelle'], 'zusammenfassung')
        self.assertEqual(self.app.detail_kompakt('2026-01-05_10-00')['titel_quelle'], 'zusammenfassung')

    def test_neue_aufnahme_erhaelt_zusammenfassung_und_titel_und_ist_idempotent(self):
        self._aufnahme_anlegen('2026-04-01_10-00', text='Wir planen den Umzug im Juni.')
        self._aufnahme_anlegen('2026-04-02_10-00', text='Abstimmung über die neue Webseite.')

        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(Zusammenfassungen, 'anfragen', side_effect=['Zusammenfassung Webseite.', 'Zusammenfassung Umzug.']) as z_mock, \
             patch('review_server.titel_aus_zusammenfassung', side_effect=['Abstimmung zur neuen Webseite', 'Planung des Umzugs im Juni']) as t_mock:
            lauf1 = self.app.nachholen(pause=0)
            self.assertEqual(lauf1['verarbeitet'], 2)
            self.assertEqual(lauf1['uebersprungen'], 0)
            self.assertEqual(lauf1['fehler'], 0)
            # Neueste zuerst
            self.assertEqual([d['name'] for d in lauf1['details']], ['2026-04-02_10-00', '2026-04-01_10-00'])
            self.assertEqual(self.app.index['2026-04-02_10-00']['titel'], 'Abstimmung zur neuen Webseite')
            self.assertEqual(self.app.index['2026-04-02_10-00']['titel_quelle'], 'zusammenfassung')
            erwartete_basis = hashlib.sha256('Zusammenfassung Webseite.'.encode()).hexdigest()
            self.assertEqual(self.app.titel.eintraege()['2026-04-02_10-00']['basis'], erwartete_basis)

            # Zweiter Lauf: vollständig idempotent, 0 verarbeitet, keine neuen API-Aufrufe
            # und kein teures detail() für bereits erledigte Aufnahmen.
            with patch.object(self.app, 'detail', side_effect=AssertionError('detail() unnötig')):
                lauf2 = self.app.nachholen(pause=0)
            self.assertEqual(lauf2['verarbeitet'], 0)
            self.assertEqual(lauf2['uebersprungen'], 2)
            self.assertEqual(lauf2['fehler'], 0)
            self.assertEqual(z_mock.call_count, 2)
            self.assertEqual(t_mock.call_count, 2)

    def test_soundcore_und_manuelle_titel_werden_nicht_ueberschrieben(self):
        self._aufnahme_anlegen('2026-04-01_10-00', text='Besprechung A', meta={'title': 'Soundcore Fest'})
        self._aufnahme_anlegen('2026-04-02_10-00', text='Besprechung B')
        self.app.titel.manuell_setzen('2026-04-02_10-00', 'Manuell Fest')
        self._aufnahme_anlegen('2026-04-03_10-00', text=None, segmente=[])

        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(Zusammenfassungen, 'anfragen', return_value='Inhaltliche Zusammenfassung.'), \
             patch('review_server.titel_aus_zusammenfassung') as t_mock:
            res_sc = self.app.zusammenfassen_und_benennen('2026-04-01_10-00')
            res_man = self.app.zusammenfassen_und_benennen('2026-04-02_10-00')
            res_leer = self.app.zusammenfassen_und_benennen('2026-04-03_10-00')

        t_mock.assert_not_called()
        self.assertEqual(res_sc, {'name': '2026-04-01_10-00', 'zusammenfassung': 'neu', 'titel': 'gesperrt', 'neuer_titel': None})
        self.assertEqual(res_man, {'name': '2026-04-02_10-00', 'zusammenfassung': 'neu', 'titel': 'gesperrt', 'neuer_titel': None})
        self.assertEqual(res_leer, {'name': '2026-04-03_10-00', 'zusammenfassung': 'uebersprungen', 'titel': 'uebersprungen', 'neuer_titel': None})
        self.assertEqual(self.app.detail('2026-04-01_10-00')['titel'], 'Soundcore Fest')
        self.assertEqual(self.app.detail('2026-04-02_10-00')['titel'], 'Manuell Fest')

    def test_dry_run_schreibt_nichts_und_ruft_keine_api(self):
        self._aufnahme_anlegen('2026-04-01_10-00', text='Ein Gespräch über Finanzen.')
        with patch.object(Zusammenfassungen, 'anfragen') as z_mock, \
             patch('review_server.titel_aus_zusammenfassung') as t_mock:
            res = self.app.nachholen(dry_run=True, pause=5.0)
        z_mock.assert_not_called()
        t_mock.assert_not_called()
        self.assertEqual(res['verarbeitet'], 1)
        self.assertEqual(res['details'][0], {
            'name': '2026-04-01_10-00',
            'zusammenfassung': 'neu',
            'titel': 'neu',
            'neuer_titel': None,
        })
        self.assertIsNone(self.app.zusammenfassungen.lesen('2026-04-01_10-00', 'x'))
        self.assertEqual(self.app.titel.eintraege(), {})

    def test_stop_event_beendet_nachholen_sauber(self):
        for i in range(1, 5):
            self._aufnahme_anlegen(f'2026-04-0{i}_10-00', text=f'Text Nummer {i}.')

        stop = threading.Event()

        def z_erstellen(text, key, teil=False, max_tokens=1200):
            stop.set()
            return 'Erste Zusammenfassung.'

        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(Zusammenfassungen, 'anfragen', side_effect=z_erstellen), \
             patch('review_server.titel_aus_zusammenfassung', return_value='Erster Titel'):
            res = self.app.nachholen(pause=0, stop=stop)
        self.assertEqual(res['verarbeitet'], 1)
        self.assertEqual(res['fehler'], 0)

    def test_fehlerzaehlung_stoppt_nach_fuenf_fehlern_in_folge(self):
        for i in range(1, 8):
            self._aufnahme_anlegen(f'2026-04-0{i}_10-00', text=f'Text {i}.')

        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(Zusammenfassungen, 'anfragen', side_effect=ValueError('Groq kaputt')) as z_mock, \
             patch('sys.stderr', io.StringIO()):
            res = self.app.nachholen(pause=0)
        self.assertEqual(res['verarbeitet'], 0)
        self.assertEqual(res['fehler'], 5)
        self.assertEqual(z_mock.call_count, 5)

    def test_fehlerzaehlung_wird_nach_erfolg_zurueckgesetzt(self):
        for i in range(1, 8):
            self._aufnahme_anlegen(f'2026-04-0{i}_10-00', text=f'Text {i}.')

        # 3 Fehler, dann 1 Erfolg (setzt Zähler zurück), dann 3 Fehler -> alle 7 bearbeitet.
        antworten = [
            ValueError('e1'), ValueError('e2'), ValueError('e3'),
            'Zusammenfassung OK.',
            ValueError('e4'), ValueError('e5'), ValueError('e6'),
        ]
        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(Zusammenfassungen, 'anfragen', side_effect=antworten), \
             patch('review_server.titel_aus_zusammenfassung', return_value='Gueltiger Titel'), \
             patch('sys.stderr', io.StringIO()):
            res = self.app.nachholen(pause=0)
        self.assertEqual(res['verarbeitet'], 1)
        self.assertEqual(res['fehler'], 6)

    def test_hintergrundschleife_aktualisiert_index_und_stoppt_sauber(self):
        self._aufnahme_anlegen('2026-04-01_10-00', text='Hintergrundtest.')
        stop = threading.Event()
        aufrufe = []

        def fake_nachholen(stop=None, **kw):
            aufrufe.append(True)
            stop.set()
            return {'verarbeitet': 0, 'uebersprungen': 1, 'fehler': 0, 'details': []}

        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.object(self.app, 'aufnahmen', wraps=self.app.aufnahmen) as aufn_mock, \
             patch.object(self.app, 'nachholen', side_effect=fake_nachholen):
            self.app.zusammenfassungen_automatisch(stop=stop)
        self.assertEqual(len(aufrufe), 1)
        aufn_mock.assert_called_once_with(neu=True)

    def test_cli_nachholen_dry_run_startet_keinen_server(self):
        self._aufnahme_anlegen('2026-04-01_10-00', text='CLI Test Gespräch.')
        ausgabe = io.StringIO()
        argv = [
            'review_server.py',
            '--daten', str(self.root),
            '--db', str(self.root / 'stimmen.sqlite3'),
            '--referenzen', str(self.root / 'leer.json'),
            '--nachholen', '--dry-run', '--limit', '1', '--pause', '0',
        ]
        with patch('sys.argv', argv), \
             patch('sys.stdout', ausgabe), \
             patch('review_server.ThreadingHTTPServer') as srv_mock:
            review_server.main()
        srv_mock.assert_not_called()
        self.assertIn('DRY-RUN', ausgabe.getvalue())
        self.assertIn('1 verarbeitet', ausgabe.getvalue())

    def test_http_api_titel_setzen_und_entfernen(self):
        self._aufnahme_anlegen('2026-04-01_10-00', meta={'title': 'Soundcore Original'})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.app = self.app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'

        def post(data, token=True):
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['X-Review-Token'] = self.app.token
            req = urllib.request.Request(base + '/api/titel', json.dumps(data).encode(), headers)
            with urllib.request.urlopen(req) as r:
                return json.load(r)

        # Ohne Token -> 403
        with self.assertRaises(urllib.error.HTTPError) as err:
            post({'aufnahme': '2026-04-01_10-00', 'titel': 'Neu'}, token=False)
        self.assertEqual(err.exception.code, 403)

        # Manuellen Titel setzen
        gesetzt = post({'aufnahme': '2026-04-01_10-00', 'titel': 'Handgesetzter Titel'})
        self.assertEqual(gesetzt, {'ok': True, 'titel': 'Handgesetzter Titel', 'titel_quelle': 'manuell'})
        with urllib.request.urlopen(base + '/api/aufnahme?name=2026-04-01_10-00&kompakt=1') as r:
            detail = json.load(r)
        self.assertEqual(detail['titel'], 'Handgesetzter Titel')
        self.assertEqual(detail['titel_quelle'], 'manuell')

        # Zu langer Titel -> 400
        with self.assertRaises(urllib.error.HTTPError) as err:
            post({'aufnahme': '2026-04-01_10-00', 'titel': 'x' * 151})
        self.assertEqual(err.exception.code, 400)

        # Leerer Titel entfernt manuellen Titel -> zurück auf automatisch (hier Soundcore)
        entfernt = post({'aufnahme': '2026-04-01_10-00', 'titel': ''})
        self.assertEqual(entfernt, {'ok': True, 'titel': 'Soundcore Original', 'titel_quelle': 'soundcore'})
        with urllib.request.urlopen(base + '/api/aufnahme?name=2026-04-01_10-00') as r:
            detail2 = json.load(r)
        self.assertEqual(detail2['titel'], 'Soundcore Original')
        self.assertEqual(detail2['titel_quelle'], 'soundcore')


class SeitFilterTest(unittest.TestCase):
    def test_seit_begrenzt_auf_neuere_aufnahmen(self):
        from types import SimpleNamespace
        app = SimpleNamespace(aufnahmen=lambda: [{'name': 'a', 'aufgenommen': '2026-01-01T10:00'},
                                                 {'name': 'b', 'aufgenommen': '2026-12-01T10:00'}],
                              zusammenfassungen=SimpleNamespace(alle=lambda: {}),
                              titel=SimpleNamespace(eintraege=lambda: {}),
                              zusammenfassen_und_benennen=lambda name, dry_run=False: {
                                  'name': name, 'zusammenfassung': 'neu', 'titel': 'neu', 'neuer_titel': None})
        res = Anwendung.nachholen(app, dry_run=True, seit='2026-06-01')
        self.assertEqual([d['name'] for d in res['details']], ['b'])


if __name__ == '__main__':
    unittest.main()
