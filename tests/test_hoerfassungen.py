import tempfile
import unittest
import wave
import subprocess
import threading
from pathlib import Path
from hoerfassungen import Hoerfassungen


class HoerfassungenTest(unittest.TestCase):
    def test_conversion_is_seekable_small_and_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'test.wav'
            with wave.open(str(source),'wb') as w:
                w.setparams((2,2,48000,0,'NONE','not compressed'));w.writeframes(b'\0'*48000*4*3)
            cache=Hoerfassungen(root/'cache')
            cache.anfordern(source)
            cache.queue.join()
            self.assertEqual(cache.status(source)['status'],'bereit')
            result=cache.ziel(source)
            self.assertLess(result.stat().st_size,source.stat().st_size/10)
            duration=float(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','default=nw=1:nk=1',str(result)]))
            self.assertAlmostEqual(duration,3,delta=.15)
            mtime=result.stat().st_mtime_ns
            cache.anfordern(source)
            self.assertEqual(result.stat().st_mtime_ns,mtime)
            source.write_bytes(source.read_bytes()+b'\0')
            self.assertNotEqual(cache.ziel(source),result)


class HoerfassungenAuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root/'test.wav'
        self.source.write_bytes(b'audio')

    def warten(self, cache):
        fertig = threading.Event()
        threading.Thread(target=lambda: (cache.queue.join(), fertig.set()), daemon=True).start()
        self.assertTrue(fertig.wait(10), 'Worker hat task_done() nicht aufgerufen')

    def test_aufraeumfehler_beendet_worker_nicht(self):
        from unittest.mock import patch
        cache = Hoerfassungen(self.root/'cache')
        echt = Path.unlink
        def unlink(pfad, missing_ok=False):
            if pfad.name.endswith('.partial.mp3'):
                raise PermissionError('nur lesbar')
            return echt(pfad, missing_ok=missing_ok)
        def kaputt(quelle, ziel, bereinigt=False):
            raise subprocess.CalledProcessError(1, 'ffmpeg', stderr=b'Unknown encoder')
        with patch('pathlib.Path.unlink', unlink), patch.object(Hoerfassungen, 'konvertieren', staticmethod(kaputt)), \
             self.assertLogs('hoerfassungen', 'ERROR') as logs:
            cache.anfordern(self.source)
            self.warten(cache)
        self.assertEqual(cache.status(self.source)['status'], 'fehler')
        self.assertTrue(any('Unknown encoder' in z for z in logs.output))
        self.assertTrue(any('nur lesbar' in z for z in logs.output))
        # Derselbe Worker verarbeitet weitere Aufträge.
        with patch.object(Hoerfassungen, 'konvertieren', staticmethod(lambda q, z, bereinigt=False: Path(z).write_bytes(b'mp3'))):
            cache.anfordern(self.source, prioritaet=-1)
            self.warten(cache)
        self.assertEqual(cache.status(self.source)['status'], 'bereit')

    def test_fertige_datei_nach_lock_wird_nicht_neu_eingereiht(self):
        from unittest.mock import patch
        cache = Hoerfassungen(self.root/'cache')
        ziel = str(cache.ziel(self.source))
        cache.jobs[ziel] = {'status': 'bereit'}
        # Erste Prüfung: noch nicht da; nach dem Lock hat der Worker sie veröffentlicht.
        with patch('pathlib.Path.is_file', side_effect=[False, True]):
            self.assertEqual(cache.anfordern(self.source), {'status': 'bereit'})
        self.assertEqual(cache.jobs[ziel], {'status': 'bereit'})
        self.assertTrue(cache.queue.empty())
