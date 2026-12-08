import io
import json
import os
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_aufteilung
from honcho_sync import HonchoSync
from import_ablage import parse_transkript
from mosslaeufe import REZEPT, ROH_ANBIETER, ROH_REZEPT
from review_server import Handler


def _make_wav_bytes(sekunden=2, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack('<h', 2000) * int(rate * sekunden))
    return buf.getvalue()


class KeepsaidErweiterungenTest(unittest.TestCase):
    def setUp(self):
        test_aufteilung.AufteilungTest.setUp(self)
        (self.root / 'audio/test.wav').write_bytes(_make_wav_bytes(20))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.server.app = self.app
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        with urllib.request.urlopen(req) as r:
            return r.status, dict(r.headers), r.read()

    def post(self, path, data, headers=None):
        h = {'Content-Type': 'application/json', 'X-Review-Token': self.app.token}
        if headers:
            h.update(headers)
        req = urllib.request.Request(self.base + path, json.dumps(data).encode(), h)
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)

    def test_etag_und_dashboard_cache_invalidation(self):
        status, headers, body = self.get('/')
        self.assertEqual(status, 200)
        self.assertIn(b'Schnellzuordnung', body)
        etag = headers.get('ETag')
        self.assertTrue(etag)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.get('/', headers={'If-None-Match': etag})
        self.assertEqual(err.exception.code, 304)

        d1 = self.app.dashboard()
        d2 = self.app.dashboard()
        self.assertIs(d1, d2)
        self.stimmen.manuell_benennen('test', 's2', 'm', 'Ben')
        d3 = self.app.dashboard()
        self.assertIsNot(d1, d3)
        self.assertEqual(d3['zuordnungen_bestaetigt'], 2)

    def test_moss_deaktivieren_und_neutranskription_ohne_moss(self):
        audio = self.root / 'audio/test.wav'
        store = self.app.moss
        store.einreihen('test', audio, 20)
        moss_result = {
            'rezept': REZEPT, 'anbieter': 'groq', 'duration': 20,
            'segments': [{'text': 'Mit MossFormer erkannt.', 'start': 1, 'end': 3}],
            'words': [{'word': 'Mit', 'start': 1, 'end': 1.5}, {'word': 'MossFormer', 'start': 1.5, 'end': 2.2}, {'word': 'erkannt.', 'start': 2.2, 'end': 3}],
        }
        store.speichern({'name': 'test', 'basis': store.basis(audio), 'anbieter': 'groq', 'status': 'bereit', 'ergebnis': moss_result}, audio)
        self.assertEqual(self.app.detail('test')['transkript'][0]['text'], 'Mit MossFormer erkannt.')

        # MossFormer2 deaktivieren (ohne GROQ_API_KEY bleibt Auftrag für MacBook/Groq in 'wartet')
        with patch.dict(os.environ, {'GROQ_API_KEY': ''}, clear=False):
            code, d = self.post('/api/moss-modus', {'aufnahme': 'test', 'aktiv': False, 'neu_transkribieren': True})
        self.assertEqual(code, 200)
        self.assertTrue(d['moss_deaktiviert'])
        self.assertEqual(d['ohne_moss']['status'], 'wartet')
        # MossFormer-Transkript ist nicht mehr aktiv
        self.assertEqual(d['transkript'][0]['text'], 'Zwei Personen sprechen.')

        # Worker holt statt MossFormer-Jobs den ohne_moss_macbook-Job
        jobs = store.jobs(self.app.aufnahmen(), self.app.audio_pfad)
        self.assertEqual([j['anbieter'] for j in jobs], [ROH_ANBIETER])

        # Ergebnis ohne MossFormer2 speichern
        roh_result = {
            'rezept': ROH_REZEPT, 'anbieter': ROH_ANBIETER, 'duration': 20,
            'segments': [{'text': 'Klar ohne MossFormer.', 'start': 0.5, 'end': 2.5}],
            'words': [{'word': 'Klar', 'start': 0.5, 'end': 1.0}, {'word': 'ohne', 'start': 1.0, 'end': 1.5}, {'word': 'MossFormer.', 'start': 1.5, 'end': 2.5}],
        }
        code, _ = self.post('/api/moss', {
            'name': 'test', 'basis': store.roh_basis(audio),
            'anbieter': ROH_ANBIETER, 'status': 'bereit', 'ergebnis': roh_result,
        })
        self.assertEqual(code, 200)
        d_raw = self.app.detail('test')
        self.assertTrue(d_raw['moss_deaktiviert'])
        self.assertEqual(d_raw['transkript'][0]['text'], 'Klar ohne MossFormer.')
        self.assertEqual([w['start'] for w in d_raw['transkript'][0]['words']], [0.5, 1.0, 1.5])

        # Wieder aktivieren schaltet sauber zurück
        _, d_on = self.post('/api/moss-modus', {'aufnahme': 'test', 'aktiv': True})
        self.assertFalse(d_on['moss_deaktiviert'])
        self.assertEqual(d_on['transkript'][0]['text'], 'Mit MossFormer erkannt.')

    def test_schnellzuordnung_bestaetigen_mehrere_und_rueckgaengig(self):
        _, _, raw = self.get('/api/schnellzuordnung')
        q = json.loads(raw)
        self.assertEqual(q['offen_gesamt'], 1)
        self.assertEqual(q['eintraege'][0]['sprecher'], 's2')
        self.assertTrue(q['eintraege'][0]['clips'])

        # Als "Mehrere Personen" markieren
        code, res = self.post('/api/schnellzuordnung', {'aktion': 'mehrere', 'aufnahme': 'test', 'sprecher': 's2'})
        self.assertEqual(code, 200)
        self.assertEqual(res['aktion'], 'mehrere')
        self.assertIn('s2', self.stimmen.lernsperren('test', 'm'))
        self.assertEqual(json.loads(self.get('/api/schnellzuordnung')[2])['offen_gesamt'], 0)
        self.assertEqual(self.app.dashboard()['mehrere_gesamt'], 1)

        # Rückgängig machen -> wieder offen, aber Stimmabdruck bleibt gesperrt
        self.post('/api/schnellzuordnung', {'aktion': 'zurueck', 'vorher_aktion': 'mehrere', 'aufnahme': 'test', 'sprecher': 's2'})
        q2 = json.loads(self.get('/api/schnellzuordnung')[2])
        self.assertEqual(q2['offen_gesamt'], 1)
        self.assertFalse(q2['eintraege'][0]['lernbar'])

        # Manuell benennen in Schnellzuordnung
        self.post('/api/schnellzuordnung', {'aktion': 'bestaetigen', 'aufnahme': 'test', 'sprecher': 's2', 'name': 'Ben'})
        self.assertEqual(self.stimmen.reviews('test', 'm')['s2'], 'Ben')
        self.assertEqual(json.loads(self.get('/api/schnellzuordnung')[2])['offen_gesamt'], 0)

    def test_keine_person_unbekannt_und_umbenennen(self):
        # Keine Person: verschwindet aus der Warteschlange, Detail kennt die Markierung
        code, res = self.post('/api/schnellzuordnung', {'aktion': 'keine', 'aufnahme': 'test', 'sprecher': 's2'})
        self.assertEqual((code, res['aktion']), (200, 'keine'))
        self.assertEqual(json.loads(self.get('/api/schnellzuordnung')[2])['offen_gesamt'], 0)
        sp = next(x for x in self.app.detail('test')['sprecher'] if x['id'] == 's2')
        self.assertTrue(sp['keine_person'])
        self.post('/api/schnellzuordnung', {'aktion': 'zurueck', 'vorher_aktion': 'keine', 'aufnahme': 'test', 'sprecher': 's2'})
        self.assertEqual(json.loads(self.get('/api/schnellzuordnung')[2])['offen_gesamt'], 1)

        # Unbekannte Person bekommt einen fortlaufenden Platzhalter
        code, res = self.post('/api/schnellzuordnung', {'aktion': 'unbekannt', 'aufnahme': 'test', 'sprecher': 's2'})
        self.assertEqual((code, res['name']), (200, 'Unbekannt 1'))
        self.assertEqual(self.stimmen.naechster_unbekannt(), 'Unbekannt 2')

        # Später einfallenden Namen überall setzen
        code, res = self.post('/api/person-umbenennen', {'alt': 'Unbekannt 1', 'neu': 'Frau Berger'})
        self.assertEqual((code, res['geaendert']), (200, 1))
        self.assertEqual(self.stimmen.reviews('test', 'm')['s2'], 'Frau Berger')
        self.assertNotIn('Unbekannt 1', self.stimmen.namen())
        with self.assertRaises(urllib.error.HTTPError) as fehler:
            self.post('/api/person-umbenennen', {'alt': 'Gibt es nicht', 'neu': 'X'})
        self.assertEqual(fehler.exception.code, 400)

    def test_suche_volltext_und_mcp(self):
        import keepsaid_mcp
        self.stimmen.manuell_benennen('test', 's1', 'm', 'Anna')
        treffer = json.loads(self.get('/api/suche?q=personen+sprechen')[2])
        self.assertEqual(treffer['gesamt'], 1)
        self.assertIn('Anna', treffer['ergebnisse'][0]['personen'])
        self.assertIn('Zwei Personen sprechen.', treffer['ergebnisse'][0]['treffer'][0])
        self.assertEqual(json.loads(self.get('/api/suche?q=gibtsnicht')[2])['gesamt'], 0)
        self.assertEqual(json.loads(self.get('/api/suche?q=sprechen&person=Bert')[2])['gesamt'], 0)
        voll = json.loads(self.get('/api/volltext?name=test')[2])
        self.assertIn('Anna, Unbekannte Person: Zwei Personen sprechen.', voll['text'])
        self.assertEqual(json.loads(self.get('/api/personen')[2])['personen'][0]['name'], 'Anna')
        with patch.object(keepsaid_mcp, 'BASIS', self.base + '/'):
            antwort = keepsaid_mcp.antwort({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                            'params': {'name': 'suchen', 'arguments': {'anfrage': 'sprechen'}}})
        self.assertFalse(antwort['isError'])
        self.assertIn('ID: test', antwort['content'][0]['text'])

    def test_mcp_ungueltige_nachrichten_beenden_server_nicht(self):
        import keepsaid_mcp
        zeilen = ['null', '[1, 2]', '"text"',
                  json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': [1]}),
                  json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': 'x'}),
                  json.dumps({'jsonrpc': '2.0', 'method': 'initialize', 'params': 5}),
                  json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'})]
        aus = io.StringIO()
        with patch('sys.stdin', io.StringIO('\n'.join(zeilen) + '\n')), patch('sys.stdout', aus):
            keepsaid_mcp.main()
        antworten = [json.loads(z) for z in aus.getvalue().splitlines()]
        self.assertEqual([a['error']['code'] for a in antworten[:3]], [-32600] * 3)
        self.assertEqual([(a['id'], a['error']['code']) for a in antworten[3:5]], [(1, -32602), (2, -32602)])
        self.assertEqual(antworten[5], {'jsonrpc': '2.0', 'id': 3, 'result': {}})
        self.assertEqual(len(antworten), 6)

    def test_ausschnitt_nutzt_moss_mp3_ohne_detail_aufruf(self):
        audio = self.root / 'audio/test.wav'
        # Fertige MossFormer2-MP3 anlegen
        moss_mp3 = self.app.moss.audio / (self.app.moss.basis(audio) + '.mp3')
        self.app.hoerfassungen.konvertieren(audio, moss_mp3, bereinigt=False)
        q = json.loads(self.get('/api/schnellzuordnung')[2])
        self.assertTrue(q['eintraege'][0]['hat_moss'])
        # /api/ausschnitt darf NICHT detail() aufrufen und liefert schnelles audio/mpeg
        with patch.object(self.app, 'detail', side_effect=AssertionError('detail() darf nicht aufgerufen werden')):
            st, hdrs, data = self.get('/api/ausschnitt?name=test&start=1&ende=5&moss=1')
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get('Content-Type'), 'audio/mpeg')
        self.assertGreater(len(data), 1000)

    def test_erkennung_lernkurve_und_live_log(self):
        # Chronologische Bestätigungen mit besser werdenden Clustern simulieren
        self.stimmen.bestaetigen('r1', 's1', 'm', 'Ben', [0.0, 1.0])
        self.stimmen.bestaetigen('r2', 's1', 'm', 'Anna', [0.98, 0.15])
        self.stimmen.bestaetigen('r3', 's1', 'm', 'Ben', [0.1, 0.99])
        self.stimmen.bestaetigen('r4', 's1', 'm', 'Anna', [0.99, 0.05])
        self.stimmen.bestaetigen('r5', 's1', 'm', 'Ben', [0.02, 0.999])

        _, _, raw = self.get('/api/erkennung?fenster=5')
        stats = json.loads(raw)
        self.assertEqual(stats['gesamt_beispiele'], 6)
        self.assertEqual(stats['geprueft'], 4)
        self.assertEqual(stats['top1_quote'], 100.0)
        self.assertEqual(stats['eindeutig_quote'], 100.0)
        self.assertEqual(stats['fehlalarm_quote'], 0.0)
        self.assertEqual(len(stats['verlauf']), 4)
        self.assertEqual(stats['live']['bekannt_geprueft'], 4)
        self.assertIn(stats['bewertung']['status'], {'stabil', 'besser'})
        self.assertEqual({p['name'] for p in stats['personen']}, {'Anna', 'Ben'})

    def test_honcho_config_sync_idempotenz_und_batch(self):
        # Config speichern (API-Key wird nie im Klartext zurückgegeben)
        code, cfg_res = self.post('/api/honcho/config', {
            'workspace': 'hermes-main',
            'base_url': 'https://api.honcho.dev',
            'api_key': 'hch-geheim-12345678',
            'peer_map': {'Anna': 'anna-hermes'},
        })
        self.assertEqual(code, 200)
        self.assertTrue(cfg_res['config']['konfiguriert'])
        self.assertNotIn('geheim', json.dumps(cfg_res))

        aufrufe = []
        def fake_req(method, url, api_key, payload=None, timeout=30):
            aufrufe.append((method, url, api_key, payload))
            return 200, {'id': 'hermes-main'}

        with patch.object(HonchoSync, '_request', side_effect=fake_req):
            _, test_res = self.post('/api/honcho/test', {})
            self.assertTrue(test_res['ok'])

            # Erster Sync sendet Workspace, Peers, Session, Messages
            _, sync1 = self.post('/api/honcho/sync', {'aufnahme': 'test', 'sofort': True})
            self.assertEqual(sync1['status'], 'bereit')
            self.assertFalse(sync1['uebersprungen'])
            msg_calls = [p for m, u, _, p in aufrufe if u.endswith('/messages')]
            self.assertEqual(len(msg_calls), 1)
            self.assertEqual(msg_calls[0]['messages'][0]['peer_id'], 'anna-hermes')

            # Zweiter Sync ohne Änderungen wird übersprungen
            vorher = len(aufrufe)
            _, sync2 = self.post('/api/honcho/sync', {'aufnahme': 'test', 'sofort': True})
            self.assertTrue(sync2['uebersprungen'])
            self.assertEqual(len(aufrufe), vorher)

            # Batch-Sync mit erzwingen=True
            code_b, batch = self.post('/api/honcho/sync', {'aufnahmen': ['test'], 'erzwingen': True})
            self.assertEqual(code_b, 202)
            for _ in range(40):
                st = json.loads(self.get('/api/honcho')[2])['batch']
                if not st['laeuft']:
                    break
                time.sleep(0.05)
            self.assertFalse(st['laeuft'])
            self.assertEqual(st['fertig'], 1)
            self.assertEqual(st['fehler'], 0)
            self.assertTrue(any(m == 'DELETE' for m, _, _, _ in aufrufe))

    def test_import_transkript_und_multipart_audio_mit_import_token(self):
        # Parser-Test (SRT + Klartext)
        segs, _, namen = parse_transkript('[00:05] Max: Hallo Team\n[00:12] Clara: Los gehts', 'meeting.txt')
        self.assertEqual(len(segs), 2)
        self.assertEqual(namen, {'speaker1': 'Max', 'speaker2': 'Clara'})

        srt_segs, _, srt_namen = parse_transkript('1\n00:00:01,000 --> 00:00:03,500\nMax: Guten Morgen\n', 'm.srt')
        self.assertEqual(srt_segs[0]['start'], 1.0)
        self.assertEqual(srt_namen['speaker1'], 'Max')

        # 1. Reiner Transkript-Import per JSON (audio-los)
        code, res = self.post('/api/import', {
            'titel': 'Kunden-Meeting',
            'quelle': 'Granola',
            'transkript': '[00:02] Max: Erster Punkt\n[00:10] Clara: Zweiter Punkt',
        })
        self.assertEqual(code, 201)
        imp_name = res['importiert']['name']
        self.assertFalse(res['aufnahme']['hat_audio'])
        self.assertEqual(len(res['aufnahme']['transkript']), 2)
        self.assertEqual({s['name'] for s in res['aufnahme']['sprecher']}, {'Max', 'Clara'})
        # Dashboard & Honcho laufen stabil mit audio-loser Aufnahme
        self.assertEqual(self.app.dashboard()['aufnahmen_gesamt'], 2)

        # 2. Multipart Audio-Upload mit KEEPSAID_IMPORT_TOKEN
        boundary = '----KeepsaidTestBoundary'
        wav_data = _make_wav_bytes(3)
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="titel"\r\n\r\nZoom Call\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="quelle"\r\n\r\nZoom\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; filename="call.wav"\r\n'
            f'Content-Type: audio/wav\r\n\r\n'
        ).encode('utf-8') + wav_data + f'\r\n--{boundary}--\r\n'.encode('utf-8')

        with patch.dict(os.environ, {'KEEPSAID_IMPORT_TOKEN': 'secret-import-token', 'GROQ_API_KEY': ''}):
            # Falscher Token -> 403
            req_bad = urllib.request.Request(
                self.base + '/api/import', body,
                {'Content-Type': f'multipart/form-data; boundary={boundary}', 'Authorization': 'Bearer falsch'},
            )
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req_bad)
            self.assertEqual(err.exception.code, 403)

            # Richtiger Token -> 201 + Audio streamt + Roh-Transkription eingereiht
            req_ok = urllib.request.Request(
                self.base + '/api/import', body,
                {'Content-Type': f'multipart/form-data; boundary={boundary}', 'Authorization': 'Bearer secret-import-token'},
            )
            with urllib.request.urlopen(req_ok) as resp:
                self.assertEqual(resp.status, 201)
                imp2 = json.load(resp)
        name2 = imp2['importiert']['name']
        self.assertTrue(imp2['aufnahme']['hat_audio'])
        self.assertEqual(imp2['aufnahme']['ohne_moss']['status'], 'wartet')
        st, _, streamed = self.get('/api/audio?name=' + name2)
        self.assertEqual(st, 200)
        self.assertEqual(streamed, wav_data)


if __name__ == '__main__':
    unittest.main()
