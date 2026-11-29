import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import test_aufteilung
from review_server import Anwendung, Handler
from stimmen import Konflikt


class ServerAuditTest(unittest.TestCase):
    def setUp(self):
        test_aufteilung.AufteilungTest.setUp(self)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.app = self.app
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def post(self, path, data, token=None):
        req = urllib.request.Request(self.base+path, json.dumps(data).encode(),
                                     {'Content-Type': 'application/json', 'X-Review-Token': token or self.app.token})
        with urllib.request.urlopen(req) as r:
            return json.load(r)

    def status(self, path, data, token=None):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post(path, data, token)
        return error.exception.code

    def test_einzeltext_konflikt_wird_in_der_transaktion_erkannt(self):
        original = self.original['segments'][0]['text']
        echtes_detail = Anwendung.detail
        aufrufe = []
        def detail_mit_parallelem_speichern(app, name):
            d = echtes_detail(app, name)
            if not aufrufe:
                # Ein anderer Request speichert zwischen Prüfung und Schreiben.
                self.stimmen.text_speichern('test', 'test.gruendlich.json', 0, original, 'Parallel gespeichert.')
            aufrufe.append(name)
            return d
        body = {'aufnahme': 'test', 'segment': 0, 'vorher': original, 'text': 'Mein Text.'}
        with patch.object(Anwendung, 'detail', detail_mit_parallelem_speichern):
            self.assertEqual(self.status('/api/text', body), 409)
        self.assertEqual(self.app.detail('test')['transkript'][0]['text'], 'Parallel gespeichert.')
        ok = self.post('/api/text', {**body, 'vorher': 'Parallel gespeichert.'})
        self.assertEqual(ok['transkript'][0]['text'], 'Mein Text.')
        self.assertEqual(self.status('/api/text', body), 409)
        self.assertEqual(self.status('/api/text', {**body, 'vorher': 'Mein Text.', 'text': 'x'*20001}), 400)
        with self.assertRaises(Konflikt):
            self.stimmen.texte_speichern('test', 'test.gruendlich.json', [(0, original, 'y')], {0: original})

    def test_nicht_ascii_token_wird_abgelehnt(self):
        self.assertEqual(self.status('/api/text', {'aufnahme': 'test'}, token='tökén'), 403)

    def test_sprechername_muss_text_sein(self):
        for name in [None, 5, ['Anna']]:
            with self.subTest(name=name):
                self.assertEqual(self.status('/api/review', {'aufnahme': 'test', 'sprecher': 's2', 'name': name}), 400)
        with self.assertRaises(ValueError):
            self.stimmen.bestaetigen('test', 's2', 'm', None, [0, 1])

    def test_gzip_gewicht_ohne_beachtung_der_schreibweise(self):
        erlaubt = Handler.gzip_erlaubt
        self.assertTrue(erlaubt('gzip'))
        self.assertTrue(erlaubt('br, GZIP ; q=0.5'))
        for kopf in ['gzip;Q=0', 'gzip ; q = 0.000', 'deflate', '', 'gzip;q=abc']:
            with self.subTest(kopf=kopf):
                self.assertFalse(erlaubt(kopf))

    def test_blockkorrektur_behaelt_sprechergrenze_im_segment(self):
        woerter = [{'word': w, 'start': t, 'end': t+.5} for w, t in
                   [('Hallo', 1), ('dort', 2), ('Guten', 6), ('Morgen', 7)]]
        (self.root/'transkripte/test.gruendlich.json').write_text(json.dumps({
            'segments': [{'start': 0, 'end': 10, 'speaker': 's1', 'text': 'Hallo dort Guten Morgen', 'words': woerter}],
            'sprecher_segmente': [{'start': 0, 'end': 5, 'speaker': 's1'}, {'start': 5, 'end': 10, 'speaker': 's2'}]}))
        d = self.app.detail('test')
        self.assertEqual([b['text'] for b in d['bloecke']], ['Hallo dort', 'Guten Morgen'])
        block = d['bloecke'][0]
        result = self.post('/api/textblock', {'aufnahme': 'test', 'block': block['id'], 'version': block['version'],
                                              'vorher': block['text'], 'text': 'Servus zusammen'})
        self.assertEqual([(b['text'], b['speaker_ids']) for b in result['bloecke']],
                         [('Servus zusammen', ['s1']), ('Guten Morgen', ['s2'])])
        self.assertEqual(result['transkript_datei'], 'test.gruendlich.json')

    def test_fehlgeschlagener_neuaufbau_behaelt_index(self):
        vorher = self.app.aufnahmen()
        with patch('review_server.brauchbarer_titel', side_effect=RuntimeError('kaputt')):
            with self.assertRaises(RuntimeError):
                self.app.aufnahmen(neu=True)
        self.assertEqual(self.app.aufnahmen(), vorher)


if __name__ == '__main__':
    unittest.main()
