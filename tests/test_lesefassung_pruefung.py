import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lesefassung import Lesefassungen, pruefen, quelle


def antwort(text):
    return io.BytesIO(json.dumps({'choices':[{'message':{'content':text},'finish_reason':'stop'}]}).encode())


class PruefungTest(unittest.TestCase):
    def test_zahlen_reihenfolge_vorzeichen_und_wiederholung(self):
        with self.assertRaises(ValueError):pruefen('Von 3 auf -5.','Von 5 auf 3.')
        with self.assertRaises(ValueError):pruefen('Von 3 auf -5.','Von 3 auf 5.')
        with self.assertRaises(ValueError):pruefen('Das kostet 2,5 Euro und 2,5 Euro.','Das kostet 2,5 Euro.')
        pruefen('Von 3 auf -5.','Von 3 auf -5.')
        pruefen('Raum 1, 1 ist frei','Raum 1 ist frei.')
        pruefen('Das kostet 1.000 Euro','Das kostet 1000 Euro.')

    def test_verneinung_und_bedingungen_bleiben_an_ihrem_ort(self):
        with self.assertRaises(ValueError):pruefen('Das ist nicht erlaubt, aber möglich.','Das ist erlaubt, aber nicht möglich.')
        with self.assertRaises(ValueError):pruefen('Wenn es regnet, gehen wir rein.','Es regnet. Wir gehen rein.')
        with self.assertRaises(ValueError):pruefen('Wir müssen das heute erledigen.','Wir können das heute erledigen.')
        with self.assertRaises(ValueError):pruefen('Das ist gut, nicht wahr, und das ist schön.','Das ist gut, nicht wahr, und das ist nicht schön.')

    def test_erlaubte_glaettungen_gehen_weiter_durch(self):
        pruefen('Dann dann gehen wir in Raum 1.','Dann gehen wir in Raum 1.')
        pruefen('ähm also ich komme morgen nicht','Morgen komme ich nicht.')
        pruefen('Wenn du kommst, dann gehen wir.','Wir gehen, wenn du kommst.')
        pruefen('ja also das das ist halt so dass wir wir am Dienstag in Raum 1 1 sind',
                'Das ist halt so, dass wir am Dienstag in Raum 1 sind.')
        pruefen('Das geht so nicht, wir brauchen einen anderen Termin','Das geht so nicht. Wir brauchen einen anderen Termin.')

    def test_unsicherheitsmarker_bleiben_erhalten(self):
        with self.assertRaises(ValueError):pruefen('Wir treffen [unklar: Maier].','Wir treffen Maier.')
        pruefen('Wir treffen [unklar: Maier].','Wir treffen [unklar: Maier].')

    def test_ergaenzungen_nur_begrenzt_und_ohne_bedeutungswoerter(self):
        with self.assertRaises(ValueError):pruefen('Wir haben Räume.','Wir haben [KI-Ergänzung: schöne, große, helle, neue] Räume.')
        with self.assertRaises(ValueError):pruefen('Wir haben Räume.','Wir haben [KI-Ergänzung: keine] Räume.')

    def test_modellmarker_werden_nicht_als_ergaenzung_vertraut(self):
        # Vier neue Wörter in einem vom Modell gesetzten Marker: kein App-Label, also strenger Retry.
        roh='Wir haben [KI-Ergänzung: schöne große helle neue] Räume.'
        with patch.dict(os.environ,{'GROQ_API_KEY':'test'}), \
             patch('lesefassung.urllib.request.urlopen',side_effect=[antwort(roh),antwort(roh)]) as call:
            with self.assertRaises(ValueError):Lesefassungen.anfragen('Wir haben Räume.')
        self.assertEqual(call.call_count,2)


class QuelleTest(unittest.TestCase):
    def test_spaeterer_teil_ohne_woerter_nutzt_nachbarwoerter_statt_blockanfang(self):
        text=('Ein langer Satz. '*400).strip()
        detail={'sprecher':[],'bloecke':[{'start':0,'end':90,'playback_start':0,'playback_end':90,'text':text,'bereiche':[],
            'words':[{'char_start':0,'start':2,'end':3},{'char_start':100,'start':30,'end':31}]}]}
        chunks=quelle(detail)
        self.assertGreater(len(chunks),1)
        self.assertEqual(chunks[1]['start'],31)
        self.assertEqual(chunks[1]['end'],90)


class FortsetzenTest(unittest.TestCase):
    def test_fortsetzen_mit_geaendertem_modell_wird_abgelehnt(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        parts=[{'text':'Erster Teil.','start':0,'end':1,'name':''},{'text':'Zweiter Teil.','start':1,'end':2,'name':''}]
        pfad=Path(tmp.name)/'r.sqlite3'
        with patch.dict(os.environ,{'GROQ_LESEFASSUNG_MODELL':'alt'}):
            basis=Lesefassungen.basis(parts)
        store=Lesefassungen(pfad);store.pool.shutdown(wait=True)
        with store.db() as db:db.execute('INSERT INTO lesefassungen VALUES (?,?,?,?,?,?)',
            ('a',basis,json.dumps(parts),json.dumps(parts[:1]),'wartet',None))
        with patch.dict(os.environ,{'GROQ_LESEFASSUNG_MODELL':'neu','GROQ_API_KEY':'test'}), \
             patch('lesefassung.lade_env'),patch.object(Lesefassungen,'anfragen',return_value='x') as call:
            store=Lesefassungen(pfad);store.pool.shutdown(wait=True)
        call.assert_not_called()
        with store.db() as db:status=db.execute('SELECT status FROM lesefassungen WHERE basis=?',(basis,)).fetchone()[0]
        self.assertEqual(status,'fehler')


if __name__=='__main__':unittest.main()
