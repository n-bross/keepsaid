import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from neutransk import Neutranskription, Uebernommen


class Stopp(BaseException):
    pass


class NeutranskVersuchTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.audio=self.root/'a.wav';self.audio.write_bytes(b'alt')
        self.neu=Neutranskription(self.root/'neu.sqlite3')

    def row(self):
        with self.neu.db() as db:return dict(db.execute("SELECT * FROM jobs WHERE name='a'").fetchone())

    def test_laufender_job_uebernimmt_nicht_seinen_ersatz(self):
        self.neu.einreihen('a',self.audio,2)
        with self.neu.db() as db:db.execute("UPDATE jobs SET status='laeuft',versuch='alt' WHERE name='a'")
        job=self.row()
        def ersetzen(wav,on_retry=None):
            self.audio.write_bytes(b'neue Aufnahme');self.neu.einreihen('a',self.audio,5)
            return {'words':[{'word':'Hallo','start':.1,'end':.5}],'segments':[]}
        with patch('neutransk.subprocess.check_output',return_value=b'{"format":{"duration":"2"}}'), \
             patch('neutransk.subprocess.run',return_value=SimpleNamespace(stdout=b'wav')), \
             patch('neutransk.filterkette',return_value='anull'), \
             patch('neutransk.Wortzeiten.transkribieren',side_effect=ersetzen):
            with self.assertRaises(Uebernommen):self.neu.verarbeiten(job)
        ersatz=self.row()
        self.assertEqual(ersatz['status'],'wartet');self.assertNotEqual(ersatz['basis'],job['basis'])
        self.assertIsNone(ersatz['versuch'])
        with self.neu.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM teile').fetchone()[0],0)
        # Auch Fehler und Retry-Planung des alten Versuchs treffen den Ersatz nicht.
        with self.assertRaises(Uebernommen):self.neu.zustand('a','fehler',fehler='x',job=job,versuch_ab=time.time()+3600)
        self.assertEqual(self.row()['status'],'wartet')

    def test_starten_erzeugt_nur_einen_worker(self):
        erzeugt=[];start=threading.Barrier(8)
        class Faden:
            def __init__(self,**kw):time.sleep(.01);erzeugt.append(self)
            def start(self):pass
        def los():start.wait();self.neu.starten()
        threads=[threading.Thread(target=los) for _ in range(8)]  # vor dem Patch: echtes Thread
        with patch.object(self.neu,'thread',None),patch('neutransk.threading.Thread',Faden):
            for t in threads:t.start()
            for t in threads:t.join()
        self.assertEqual(len(erzeugt),1)

    def test_cloud_worker_holt_abgelaufene_lokale_leases_zurueck(self):
        self.neu.einreihen('a',self.audio,2)
        job=self.neu.lokal_uebernehmen()
        with self.neu.db() as db:db.execute("UPDATE jobs SET versuch_ab=? WHERE name='a'",(time.time()-1,))
        # Ohne Rückholung fände der Worker nichts und würde warten: dann ebenfalls abbrechen.
        with patch.object(self.neu,'verarbeiten',side_effect=Stopp),patch.object(self.neu.wakeup,'wait',side_effect=Stopp):
            with self.assertRaises(Stopp):self.neu.arbeiten()
        row=self.row()
        self.assertEqual(row['status'],'laeuft');self.assertIsNone(row['fehler'])
        self.assertNotEqual(row['versuch'],job['token'])
        with self.assertRaises(ValueError):self.neu.lokal_ergebnis({**job,'aktion':'fortschritt','fortschritt':5})

    def test_unbekannte_dauer_wird_serverseitig_geprueft_und_segmente_als_float(self):
        self.neu.einreihen('a',self.audio,None)
        job=self.neu.lokal_uebernehmen()
        ergebnis={'duration':20,'segments':[{'start':'4','end':6,'text':'Hallo'}],'words':[]}
        with patch('neutransk.subprocess.check_output',return_value=b'{"format":{"duration":"40"}}'):
            with self.assertRaises(ValueError):self.neu.lokal_ergebnis({**job,'ergebnis':ergebnis})
        with patch('neutransk.subprocess.check_output',return_value=b'{"format":{"duration":"20.4"}}'):
            self.neu.lokal_ergebnis({**job,'ergebnis':ergebnis})
        row=self.row()
        self.assertEqual(row['status'],'bereit');self.assertEqual(row['dauer'],20.4)
        self.assertEqual(json.loads(row['daten'])['segments'][0]['start'],4.0)
        self.assertIsInstance(json.loads(row['daten'])['segments'][0]['start'],float)


if __name__=='__main__':unittest.main()
