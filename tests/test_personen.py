"""Personen-Übersicht, Umbenennen/Zusammenführen und nachträgliche Umzuordnung."""
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import test_aufteilung
from review_server import Anwendung, Handler, Quelle
from stimmen import Konflikt, Stimmen


class PersonenTest(unittest.TestCase):
    def setUp(self):
        test_aufteilung.AufteilungTest.setUp(self)
        # Zweite Aufnahme: Anna (s1) und eine offene Stimme (s2).
        (self.root / 'audio/zwei.wav').touch()
        (self.root / 'transkripte/zwei.gruendlich.json').write_text(json.dumps({
            'segments': [{'start': 0, 'end': 9, 'speaker': 's1', 'text': 'Noch ein Gespräch.'}],
            'sprecher_segmente': [{'start': 0, 'end': 3, 'speaker': 's1'},
                                  {'start': 3, 'end': 6, 'speaker': 's2'},
                                  {'start': 6, 'end': 9, 'speaker': 's1'}]}))
        (self.root / 'stimmprofile/zwei.stimmen.json').write_text(json.dumps({
            'modell': 'm', 'sprecher': {'s1': {'vektor': [1, 0]}, 's2': {'vektor': [0, 1]}}}))
        self.stimmen.bestaetigen('zwei', 's1', 'm', 'Anna', [1, 0])
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.app = self.app
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f'http://127.0.0.1:{server.server_port}'

    def get(self, pfad):
        with urllib.request.urlopen(self.base + pfad) as r:
            return json.load(r)

    def post(self, pfad, data):
        req = urllib.request.Request(self.base + pfad, json.dumps(data).encode(),
                                     {'Content-Type': 'application/json', 'X-Review-Token': self.app.token})
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)

    def person(self, name):
        return next(p for p in self.app.personen()['personen'] if p['name'] == name)

    def test_uebersicht_zeigt_aufnahmen_sprechanteil_und_offene_stimmen(self):
        res = self.get('/api/personen')
        anna = next(p for p in res['personen'] if p['name'] == 'Anna')
        self.assertEqual(sorted(anna['aufnahmen']), ['test', 'zwei'])
        test = next(s for s in anna['stimmen'] if s['aufnahme'] == 'test')
        self.assertEqual((test['sprecher'], test['sekunden'], test['beitraege'], test['start']), ('s1', 18.0, 2, 0))
        self.assertEqual(anna['sekunden'], 24.0)
        self.assertEqual(anna['beitraege'], 4)
        self.assertEqual({(o['aufnahme'], o['sprecher']) for o in res['offen']}, {('test', 's2'), ('zwei', 's2')})
        self.assertTrue(all(o['status'] == 'offen' for o in res['offen']))

    def test_umzuordnen_unbekannt_und_keine_person(self):
        # Falsch zugeordnete Stimme einer anderen Person geben.
        self.post('/api/schnellzuordnung', {'aktion': 'bestaetigen', 'aufnahme': 'zwei', 'sprecher': 's1', 'name': 'Ben'})
        self.assertEqual(self.person('Anna')['aufnahmen'], ['test'])
        self.assertEqual(self.person('Ben')['aufnahmen'], ['zwei'])
        # Als "Unbekannt N" markieren.
        _, res = self.post('/api/schnellzuordnung', {'aktion': 'unbekannt', 'aufnahme': 'zwei', 'sprecher': 's2'})
        self.assertEqual(self.person(res['name'])['aufnahmen'], ['zwei'])
        # Als "keine Person" markieren: verschwindet aus Personen und offenen Stimmen.
        self.post('/api/schnellzuordnung', {'aktion': 'keine', 'aufnahme': 'test', 'sprecher': 's2'})
        uebersicht = self.app.personen()
        self.assertNotIn(('test', 's2'), {(o['aufnahme'], o['sprecher']) for o in uebersicht['offen']})
        # Zuordnung lösen: wieder offen.
        self.post('/api/schnellzuordnung', {'aktion': 'zurueck', 'aufnahme': 'zwei', 'sprecher': 's1'})
        self.assertIn(('zwei', 's1'), {(o['aufnahme'], o['sprecher']) for o in self.app.personen()['offen']})
        self.assertEqual(self.app.detail('zwei')['sprecher'][0]['name'], None)

    def test_umbenennen_aktualisiert_detail_suche_und_personen(self):
        self.post('/api/person-umbenennen', {'alt': 'Anna', 'neu': 'Anna Berger'})
        self.assertEqual(self.app.detail('test')['sprecher'][0]['name'], 'Anna Berger')
        self.assertIn('Anna Berger', self.get('/api/volltext?name=test')['personen'])
        self.assertEqual(self.get('/api/suche?q=noch&person=Berger')['gesamt'], 1)
        self.assertEqual(sorted(self.person('Anna Berger')['aufnahmen']), ['test', 'zwei'])
        self.assertNotIn('Anna', self.stimmen.namen())
        # Groß-/Kleinschreibung derselben Person korrigieren ist keine Kollision.
        self.stimmen.umbenennen('Anna Berger', 'anna berger')
        self.assertIn('anna berger', self.stimmen.namen())

    def test_kollision_braucht_bestaetigung_und_fuehrt_dann_zusammen(self):
        self.stimmen.manuell_benennen('zwei', 's2', 'm', 'Ben')
        with self.assertRaises(urllib.error.HTTPError) as fehler:
            self.post('/api/person-umbenennen', {'alt': 'Ben', 'neu': 'anna'})
        self.assertEqual(fehler.exception.code, 409)
        self.assertIn('Zusammenführen', json.load(fehler.exception)['error'])
        self.assertEqual(self.stimmen.reviews('zwei', 'm')['s2'], 'Ben')
        _, res = self.post('/api/person-umbenennen', {'alt': 'Ben', 'neu': 'anna', 'zusammenfuehren': True})
        # Beim Zusammenführen gewinnt die vorhandene Schreibweise.
        self.assertEqual(self.stimmen.reviews('zwei', 'm')['s2'], 'Anna')
        self.assertNotIn('Ben', res['namen'])
        self.assertEqual(self.person('Anna')['beitraege'], 5)

    def test_ungueltige_umbenennungen(self):
        for alt, neu in [('Anna', ''), ('Anna', 'Anna'), ('Gibt es nicht', 'X'), ('Anna', 'x' * 121)]:
            with self.assertRaises(ValueError):
                self.stimmen.umbenennen(alt, neu)
        with self.assertRaises(Konflikt):
            self.stimmen.manuell_benennen('zwei', 's2', 'm', 'Ben')
            self.stimmen.umbenennen('Ben', 'Anna')

    def test_referenzstimme_umbenennen_ueber_alias(self):
        (self.root / 'refs.json').write_text(json.dumps({'Opa': {'modell': 'm', 'vektor': [0, 1]}}))
        stimmen = Stimmen(self.stimmen.pfad, self.root / 'refs.json')
        app = Anwendung(Quelle('', self.root), stimmen)
        self.assertIn('Opa', stimmen.namen())
        self.assertEqual(stimmen.vorschlag([0, 1], 'm')['name'], 'Opa')
        stimmen.umbenennen('Opa', 'Opa Karl')
        self.assertNotIn('Opa', stimmen.namen())
        self.assertIn('Opa Karl', stimmen.namen())
        self.assertEqual(stimmen.vorschlag([0, 1], 'm')['name'], 'Opa Karl')
        self.assertIn('Opa Karl', [p['name'] for p in app.personen()['personen']])

    def test_sprecher_zeiten_im_kompakten_detail(self):
        d = self.app.detail_kompakt('test')
        self.assertEqual(d['sprecher_zeiten'], {'s1': [[0, 10], [12, 20]], 's2': [[10, 12]]})
        self.assertEqual(Anwendung.sprecher_zeiten([
            {'start': 0, 'end': 2, 'speaker': 'a'}, {'start': 2.5, 'end': 4, 'speaker': 'a'},
            {'start': 9, 'end': 10, 'speaker': 'a'}, {'start': 1, 'end': 3, 'speaker': '__unzugeordnet__'}]),
            {'a': [[0, 4], [9, 10]]})


if __name__ == '__main__':
    unittest.main()
