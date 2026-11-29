"""Regressionstests für Worker, Titel, Zusammenfassung und Rauschfilter (ohne Netz und ohne GPU)."""
import fcntl
import io
import json
import math
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

import moss_worker
import neu_mlx_worker
import rauschfilter
import titel
import transcribe_mlx
import worker_mac as worker
from zusammenfassung import GRENZE, Zusammenfassungen


class Abbruch(Exception):
    """Beendet die Endlosschleifen der Worker im Test."""


def groq_modul():
    modul = types.ModuleType('groq')
    modul.Groq = MagicMock()
    modul.APIError = type('APIError', (Exception,), {})
    return modul


def mlx_lm_module(antwort='Lokaler Titel über das Testthema'):
    mlx_lm = types.ModuleType('mlx_lm')
    tokenizer = MagicMock()
    tokenizer.apply_chat_template.return_value = 'prompt'
    mlx_lm.load = MagicMock(return_value=(MagicMock(), tokenizer))
    mlx_lm.generate = MagicMock(return_value=antwort)
    sample_utils = types.ModuleType('mlx_lm.sample_utils')
    sample_utils.make_sampler = MagicMock()
    return {'mlx_lm': mlx_lm, 'mlx_lm.sample_utils': sample_utils}


def wav_schreiben(pfad, sekunden, rate=16000):
    with wave.open(str(pfad), 'wb') as w:
        w.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        w.writeframes(b'\0\0' * int(sekunden * rate))


TEXT = 'Ein ausreichend langer Text über Tests, Worker und Transkripte.'


class TitelTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.multiple(titel, BASIS=Path(tmp.name), _modell=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ohne_cloud_bleibt_text_lokal(self):
        groq = groq_modul()
        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.dict(sys.modules, {'groq': groq, **mlx_lm_module()}):
            self.assertEqual(titel.erstelle_titel('a', TEXT, cloud=False), 'Lokaler Titel über das Testthema')
        groq.Groq.assert_not_called()

    def test_cachefehler_loest_keine_zweite_inferenz_aus(self):
        groq = groq_modul()
        groq.Groq.return_value.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content='Titel aus der Cloud zum Test'))])
        module = mlx_lm_module()
        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.dict(sys.modules, {'groq': groq, **module}), \
             patch.object(titel.Titel, 'speichern', side_effect=sqlite3.OperationalError('locked')):
            with self.assertRaises(sqlite3.OperationalError):
                titel.erstelle_titel('b', TEXT)
        module['mlx_lm'].generate.assert_not_called()

    def test_groq_fehler_ohne_transkript_im_log(self):
        groq = groq_modul()
        groq.Groq.return_value.chat.completions.create.side_effect = RuntimeError(TEXT)
        fehler = io.StringIO()
        with patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test'}), \
             patch.dict(sys.modules, {'groq': groq, **mlx_lm_module()}), patch('sys.stderr', fehler):
            self.assertEqual(titel.erstelle_titel('c', TEXT), 'Lokaler Titel über das Testthema')
        self.assertIn('RuntimeError', fehler.getvalue())
        self.assertNotIn('Transkripte', fehler.getvalue())
        self.assertNotIn('gsk_test', fehler.getvalue())


class WorkerMacTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def lauf(self, sprecher_segmente, sekunden=300, **kw):
        hochgeladen = []
        mlx = MagicMock()
        mlx.transcribe.return_value = {'segments': [{'start': 0.0, 'end': 2.0, 'text': 'Hallo zusammen'}]}
        bibliothek = MagicMock()
        bibliothek.reviews.return_value = {}

        def nach_wav(quelle, ziel):
            ziel.write_bytes(b'RIFF')
            return np.zeros(int(sekunden * 16000), dtype=np.float32)

        with patch.object(worker, 'WORK', self.root), \
             patch.object(worker, 'holen'), \
             patch.object(worker, 'hochladen', side_effect=lambda p, o: hochgeladen.append(p.name)), \
             patch.object(worker, 'nach_wav', side_effect=nach_wav), \
             patch.object(worker, 'modelle_sicherstellen', return_value=(None, None)), \
             patch.object(worker, 'diarisieren', return_value=sprecher_segmente), \
             patch.object(worker, 'stimmabdruecke', return_value={}), \
             patch.object(worker, 'stimmenbibliothek', return_value=bibliothek), \
             patch.object(worker, 'erstelle_titel', return_value='Titel') as titel_mock, \
             patch.dict(sys.modules, {'mlx_whisper': mlx}):
            summary = worker.verarbeite('x', '.wav', 'schnell', True, **kw)
        return summary, hochgeladen, titel_mock

    def test_json_zuletzt_redeanteil_ungerundet_und_titel_lokal(self):
        segmente = [{'start': i, 'end': i + 0.34, 'speaker': 'speaker1'} for i in range(100)]
        summary, hochgeladen, titel_mock = self.lauf(segmente, groq_aktiv=False)
        self.assertEqual(hochgeladen, ['x.schnell.md', 'x.stimmen.json', 'x.schnell.json'])
        self.assertEqual(summary['redeanteil_sekunden'], {'speaker1': 34.0})
        self.assertIs(titel_mock.call_args.kwargs['cloud'], False)
        # Zwischendateien liegen in einem eigenen Verzeichnis, das danach verschwindet.
        self.assertEqual([p.name for p in self.root.iterdir()], ['.worker.lock'])

    def test_stimmabdruck_budget_je_ausschnitt(self):
        laengen = []

        class Stream:
            def accept_waveform(self, sample_rate, waveform):
                laengen.append(len(waveform))

            def input_finished(self):
                pass

        extractor = MagicMock()
        extractor.create_stream.side_effect = Stream
        extractor.compute.return_value = [1.0, 0.0]
        sherpa = types.ModuleType('sherpa_onnx')
        sherpa.SpeakerEmbeddingExtractor = MagicMock(return_value=extractor)
        sherpa.SpeakerEmbeddingExtractorConfig = MagicMock()
        samples = np.zeros(120 * 16000, dtype=np.float32)
        with patch.dict(sys.modules, {'sherpa_onnx': sherpa}):
            profile = worker.stimmabdruecke(samples, [{'start': 0, 'end': 100, 'speaker': 's'},
                                                      {'start': 100, 'end': 110, 'speaker': 's'}], None)
        self.assertEqual(laengen, [int(worker.PROFIL_SEKUNDEN * 16000)])
        self.assertEqual(profile['s']['sekunden_genutzt'], worker.PROFIL_SEKUNDEN)
        self.assertEqual(profile['s']['sekunden_gesamt'], 110)

    def test_groq_groessenlimit_gilt_fuer_die_wav(self):
        groq = groq_modul()
        mlx = MagicMock()
        mlx.transcribe.return_value = {'segments': []}

        def nach_wav(quelle, ziel):
            ziel.write_bytes(b'\0' * (2 * 1024 * 1024))
            return np.zeros(16000 * 10, dtype=np.float32)

        with patch.object(worker, 'WORK', self.root), patch.object(worker, 'holen'), \
             patch.object(worker, 'hochladen'), patch.object(worker, 'nach_wav', side_effect=nach_wav), \
             patch.object(worker, 'erstelle_titel', return_value=None), \
             patch.object(worker, 'GROQ_API_KEY', 'gsk_test'), patch.object(worker, 'GROQ_MAX_DATEIGROESSE_MB', 1), \
             patch.dict(sys.modules, {'groq': groq, 'mlx_whisper': mlx}):
            summary = worker.verarbeite('x', '.ogg', 'schnell', False)
        groq.Groq.assert_not_called()
        self.assertFalse(summary['modell'].startswith('groq/'))

    def test_nur_mit_fehler_endet_nicht_erfolgreich(self):
        with patch.object(worker, 'WORK', self.root), \
             patch.object(worker, 'liste', return_value=['audio/x.ogg']), \
             patch.object(worker, 'verarbeite', side_effect=RuntimeError('kaputt')), \
             patch('sys.argv', ['worker_mac.py', '--nur', 'x']):
            self.assertEqual(worker.main(), 1)

    def test_loop_wartet_wenn_nichts_vorankommt(self):
        with patch.object(worker, 'WORK', self.root), \
             patch.object(worker, 'offene', return_value=[('x', '.ogg')]), \
             patch.object(worker, 'verarbeite', side_effect=RuntimeError('kaputt')) as verarbeite, \
             patch.object(worker.time, 'sleep', side_effect=Abbruch) as sleep, \
             patch('sys.argv', ['worker_mac.py', '--loop', '--limit', '1']):
            with self.assertRaises(Abbruch):
                worker.main()
        sleep.assert_called_once_with(300)
        self.assertEqual(verarbeite.call_count, 1)


class NeuMlxWorkerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / 'work/neulauf'
        self.work.mkdir(parents=True)
        self.basis = 'a' * 64
        self.job = {'name': 'x', 'basis': self.basis, 'token': 't', 'datei': 'x.ogg', 'dauer': 20.0}

    def test_kaputte_auftragsdatei_wird_verworfen(self):
        current = self.work / 'auftrag.json'
        current.write_text('{"name": "x", "ba')
        with patch.object(neu_mlx_worker, 'log'):
            self.assertIsNone(neu_mlx_worker.auftrag_lesen(current))
        self.assertFalse(current.exists())
        neu_mlx_worker.atomic_write(current, json.dumps(self.job))
        self.assertEqual(neu_mlx_worker.auftrag_lesen(current), self.job)

    def einmal(self, fehler):
        (self.work / 'auftrag.json').write_text(json.dumps(self.job))
        (self.work / (self.basis + '.json')).write_text('{"next": 240, "segments": [], "words": []}')
        (self.work / (self.basis + '.ogg')).write_bytes(b'audio')
        lock_frei = []

        def sleep(_):
            with open(self.root / 'work/.worker.lock', 'a') as fd:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_frei.append(True)
                except BlockingIOError:
                    lock_frei.append(False)
            raise Abbruch

        with patch.object(neu_mlx_worker, 'WORK', self.work), patch.object(neu_mlx_worker, 'ROOT', self.root), \
             patch.object(neu_mlx_worker, 'process', side_effect=fehler), patch.object(neu_mlx_worker, 'log') as log, \
             patch.object(neu_mlx_worker.time, 'sleep', side_effect=sleep):
            with self.assertRaises(Abbruch):
                neu_mlx_worker.main()
        self.assertEqual(lock_frei, [True])
        return log

    @staticmethod
    def http_fehler(code, grund):
        return urllib.error.HTTPError('http://nas/api/neu-lokal', code, 'Bad Request', {},
                                      io.BytesIO(json.dumps({'error': grund}).encode()))

    def test_abgelehntes_ergebnis_wird_nicht_erneut_gesendet(self):
        log = self.einmal(self.http_fehler(400, 'Ergebnis passt nicht zur Audiodauer.'))
        self.assertFalse((self.work / 'auftrag.json').exists())
        self.assertFalse((self.work / (self.basis + '.json')).exists())
        self.assertIn('Ergebnis passt nicht zur Audiodauer.', log.call_args.args)

    def test_veralteter_lease_behaelt_checkpoint(self):
        self.einmal(self.http_fehler(400, 'Lokaler Auftrag wurde inzwischen geändert.'))
        self.assertFalse((self.work / 'auftrag.json').exists())
        self.assertTrue((self.work / (self.basis + '.json')).exists())

    def test_backoff_ausserhalb_der_gpu_sperre(self):
        self.einmal(RuntimeError('Netz weg'))
        self.assertTrue((self.work / 'auftrag.json').exists())

    def test_audio_cache_nach_basis(self):
        mlx = MagicMock()
        mlx.transcribe.return_value = {'segments': []}
        geladen = []

        def run(args, check):
            geladen.append(Path(args[args.index('-o') + 1]).name)
            Path(args[args.index('-o') + 1]).write_bytes(b'audio')

        (self.work / 'x.ogg').write_bytes(b'alte Fassung')
        with patch.object(neu_mlx_worker, 'WORK', self.work), patch.object(neu_mlx_worker, 'log'), \
             patch.object(neu_mlx_worker.subprocess, 'run', side_effect=run), \
             patch.object(neu_mlx_worker.subprocess, 'check_output', return_value=b'20.0'), \
             patch.object(neu_mlx_worker, 'wav_bereinigen'), patch.object(neu_mlx_worker, 'api'), \
             patch.dict(sys.modules, {'mlx_whisper': mlx}):
            neu_mlx_worker.process(self.job)
        self.assertEqual(geladen, [self.basis + '.ogg.download'])


class MossWorkerTest(unittest.TestCase):
    def test_fortschrittsfehler_beendet_den_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            prozess = MagicMock()
            prozess.stdout = io.StringIO('{"fortschritt": 5}\n')
            with patch.object(moss_worker, 'download', return_value=Path(tmp) / 'source.ogg'), \
                 patch.object(moss_worker, 'log'), \
                 patch.object(moss_worker.subprocess, 'Popen', return_value=prozess), \
                 patch.object(moss_worker, 'update', side_effect=urllib.error.URLError('weg')):
                with self.assertRaises(urllib.error.URLError):
                    moss_worker.enhance({'name': 'x', 'basis': 'b' * 64, 'datei': 'x.ogg'})
        prozess.terminate.assert_called_once()
        prozess.wait.assert_called()
        self.assertTrue(prozess.stdout.closed)


class ZusammenfassungTest(unittest.TestCase):
    def test_finaler_prompt_bleibt_begrenzt(self):
        aufrufe = []

        def anfragen(text, key, teil=False):
            aufrufe.append((len(text), teil))
            return 'T' * 6000 if teil else 'Gesamt'

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'GROQ_API_KEY': 'test-key'}), \
             patch.object(Zusammenfassungen, 'anfragen', side_effect=anfragen):
            store = Zusammenfassungen(Path(tmp) / 'z.sqlite3')
            self.assertEqual(store.erstellen('lang', 'A' * GRENZE * 5)['text'], 'Gesamt')
        self.assertEqual(aufrufe[-1][1], False)
        self.assertTrue(all(laenge <= GRENZE for laenge, _ in aufrufe))

    @staticmethod
    def antwort(inhalt, grund='stop'):
        return io.BytesIO(json.dumps({'choices': [{'message': {'content': inhalt}, 'finish_reason': grund}]}).encode())

    def test_abgeschnittene_antwort_wird_nicht_uebernommen(self):
        with patch('zusammenfassung.urllib.request.urlopen',
                   side_effect=[self.antwort('Halb', 'length'), self.antwort('Vollständig.')]) as transport:
            self.assertEqual(Zusammenfassungen.anfragen('Inhalt', 'k'), 'Vollständig.')
        self.assertEqual(json.loads(transport.call_args.args[0].data)['max_tokens'], 4000)
        with patch('zusammenfassung.urllib.request.urlopen',
                   side_effect=[self.antwort('Halb', 'length'), self.antwort('Halb', 'length')]), \
             self.assertRaises(ValueError):
            Zusammenfassungen.anfragen('Inhalt', 'k')

    def test_timeout_wird_zu_valueerror(self):
        with patch('zusammenfassung.urllib.request.urlopen', side_effect=TimeoutError()), \
             self.assertRaises(ValueError):
            Zusammenfassungen.anfragen('Inhalt', 'k')


class TranscribeMlxTest(unittest.TestCase):
    def test_groq_dauerlimit_und_echte_wav_dauer(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            groq = groq_modul()
            mlx = MagicMock()
            mlx.transcribe.return_value = {'segments': [{'start': 0.0, 'end': 0.5, 'text': 'Hallo'}]}
            hochgeladen = []

            def curl(*args):
                if args[0] == '-o':
                    Path(args[1]).write_bytes(b'ogg')
                else:
                    hochgeladen.append(Path(args[1]).name)

            ausgabe = io.StringIO()
            with patch.object(transcribe_mlx, 'WORK', work), patch.object(transcribe_mlx, 'curl', side_effect=curl), \
                 patch.object(transcribe_mlx, 'wav_bereinigen', side_effect=lambda q, z: wav_schreiben(z, 3)), \
                 patch.dict(os.environ, {'GROQ_API_KEY': 'gsk_test', 'GROQ_MAX_SEKUNDEN': '2'}), \
                 patch.dict(sys.modules, {'groq': groq, 'mlx_whisper': mlx}), \
                 patch('sys.argv', ['transcribe_mlx.py', 'x']), patch('sys.stdout', ausgabe):
                self.assertEqual(transcribe_mlx.main(), 0)
            groq.Groq.assert_not_called()
            summary = json.loads(ausgabe.getvalue().strip().splitlines()[-1])
            self.assertEqual(summary['audio_sekunden'], 3.0)
            self.assertEqual(hochgeladen, ['x.schnell.json', 'x.schnell.md'])
            self.assertEqual(list(work.iterdir()), [])


class RauschfilterPfadTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which(rauschfilter.ffmpeg()) and rauschfilter.MODELL.is_file(),
                         'ffmpeg oder Rauschfilter-Modell fehlt')
    def test_modellpfad_mit_apostroph(self):
        with tempfile.TemporaryDirectory() as tmp:
            ordner = Path(tmp) / "Nutzer's Mac, [Test]; a:b"
            ordner.mkdir()
            shutil.copy(rauschfilter.MODELL, ordner / 'bd.rnnn')
            quelle, ziel = Path(tmp) / 'ton.wav', Path(tmp) / 'aus.wav'
            with wave.open(str(quelle), 'wb') as w:
                w.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                w.writeframes(b''.join(struct.pack('<h', int(3000 * math.sin(i / 20))) for i in range(48000)))
            rauschfilter.filterkette.cache_clear()
            self.addCleanup(rauschfilter.filterkette.cache_clear)
            with patch.object(rauschfilter, 'MODELL', ordner / 'bd.rnnn'):
                try:
                    rauschfilter.wav_bereinigen(quelle, ziel)
                except subprocess.CalledProcessError as exc:
                    self.fail(exc.stderr.decode(errors='replace'))
            with wave.open(str(ziel), 'rb') as w:
                self.assertAlmostEqual(w.getnframes() / w.getframerate(), 1, delta=.02)


if __name__ == '__main__':
    unittest.main()
