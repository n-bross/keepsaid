import datetime
import tempfile
import unittest
from pathlib import Path

from kategorien import HomeAssistant, Kategorien, lokal_zu_epoch, startzeit

PRAXIS = (48.1372, 11.5756)


class OhneHA(HomeAssistant):
    def __init__(self, punkte=()):
        super().__init__(url='http://ha', token='x', entity='device_tracker.test')
        self.punkte = list(punkte)

    def berechtigung(self):
        return 'Authorized when in use'

    def verlauf(self, seit):
        return [p for p in self.punkte if p[0] >= seit]


class KategorienTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.k = Kategorien(Path(self.tmp.name) / 'kategorien.sqlite3', ha=OhneHA())

    def tearDown(self):
        self.tmp.cleanup()

    def eintrag(self, name, aufgenommen, dauer=3000):
        return {'name': name, 'aufgenommen': aufgenommen, 'dauer': dauer}

    def test_zeitzone_berlin_sommer_und_winter(self):
        winter = lokal_zu_epoch(datetime.datetime(2026, 12, 8, 14, 0))
        sommer = lokal_zu_epoch(datetime.datetime(2026, 7, 8, 14, 0))
        self.assertEqual(datetime.datetime.fromtimestamp(winter, datetime.timezone.utc).hour, 13)
        self.assertEqual(datetime.datetime.fromtimestamp(sommer, datetime.timezone.utc).hour, 12)

    def test_startzeit_aus_dateiname(self):
        self.assertEqual(startzeit({'name': '2026-12-01_085948_x'}), datetime.datetime(2026, 12, 1, 8, 59, 48))

    def test_ortsregel_mit_ha_position(self):
        start = datetime.datetime(2026, 12, 1, 14, 5)
        epoch = lokal_zu_epoch(start)
        self.k.ha.punkte = [(epoch - 1800, *PRAXIS, 20.0), (epoch - 7200, 48.0, 9.9, 10.0)]
        self.assertEqual(self.k.ha_sync(), 2)
        self.assertTrue(self.k.uebersicht([])['ha']['nur_im_vordergrund'])
        self.k.regel_speichern({'kategorie': 'Therapie', 'ortname': 'Praxis', 'lat': PRAXIS[0] + 0.0005, 'lon': PRAXIS[1], 'radius': 150})
        r = self.k.beschriften([self.eintrag('a', start.isoformat())])[0]
        self.assertEqual((r['kategorie'], r['kategorie_quelle'], r['ortname']), ('Therapie', 'ort', 'Praxis'))
        self.assertEqual(r['ort']['alter_min'], 30 + 5)  # Position etwas nach Start (halbe Dauer, max 5 min)

    def test_ort_weit_weg_oder_zu_alt_passt_nicht(self):
        start = datetime.datetime(2026, 12, 1, 14, 5)
        epoch = lokal_zu_epoch(start)
        self.k.punkte_speichern([(epoch - 13 * 3600, *PRAXIS, 5.0)])
        self.k.regel_speichern({'kategorie': 'Therapie', 'lat': PRAXIS[0], 'lon': PRAXIS[1], 'radius': 100})
        r = self.k.beschriften([self.eintrag('a', start.isoformat())])[0]
        self.assertIsNone(r['kategorie'])
        self.assertIsNone(r['ort'])

    def test_zeitregel_rueckwirkend_und_manuell_hat_vorrang(self):
        self.k.regel_speichern({'kategorie': 'Therapie', 'wochentage': [1], 'von': '13:30', 'bis': '15:00'})
        dienstag = self.eintrag('di', '2025-03-04T14:00:00')
        mittwoch = self.eintrag('mi', '2025-03-05T14:00:00')
        a, b = self.k.beschriften([dienstag, mittwoch])
        self.assertEqual((a['kategorie'], a['kategorie_quelle']), ('Therapie', 'zeit'))
        self.assertIsNone(b['kategorie'])
        self.k.setzen('di', '')
        self.k.setzen('mi', 'Arbeit')
        a, b = self.k.beschriften([dienstag, mittwoch])
        self.assertEqual((a['kategorie'], a['kategorie_quelle']), (None, 'manuell'))
        self.assertEqual(b['kategorie'], 'Arbeit')
        self.k.setzen('di', None)
        self.assertEqual(self.k.beschriften([dienstag])[0]['kategorie'], 'Therapie')

    def test_ort_und_zeit_schlaegt_nur_ort(self):
        start = datetime.datetime(2026, 12, 1, 9, 0)
        self.k.punkte_speichern([(lokal_zu_epoch(start) - 60, *PRAXIS, 10.0)])
        self.k.regel_speichern({'kategorie': 'Büro', 'lat': PRAXIS[0], 'lon': PRAXIS[1], 'radius': 500})
        self.k.regel_speichern({'kategorie': 'Therapie', 'lat': PRAXIS[0], 'lon': PRAXIS[1], 'radius': 500, 'wochentage': [1]})
        self.assertEqual(self.k.beschriften([self.eintrag('a', start.isoformat())])[0]['kategorie'], 'Therapie')

    def test_uebersicht_zaehlt_treffer(self):
        self.k.regel_speichern({'kategorie': 'Therapie', 'von': '22:00', 'bis': '02:00'})
        u = self.k.uebersicht([self.eintrag('a', '2026-01-01T23:30:00'), self.eintrag('b', '2026-01-01T12:00:00')])
        self.assertEqual(u['regeln'][0]['treffer'], 1)
        self.assertEqual(u['zaehlung'], {'Therapie': 1})

    def test_ungueltige_regeln(self):
        for d in ({'kategorie': ''}, {'kategorie': 'X'}, {'kategorie': 'X', 'von': '10:00'},
                  {'kategorie': 'X', 'von': '25:00', 'bis': '26:00'}, {'kategorie': 'X', 'lat': 100, 'lon': 0}):
            with self.assertRaises(ValueError):
                self.k.regel_speichern(d)

    def test_ha_punkt_parsen(self):
        p = HomeAssistant._punkt({'last_updated': '2026-12-06T14:12:13+00:00',
                                  'attributes': {'latitude': 48.0, 'longitude': 9.9, 'gps_accuracy': 9}})
        self.assertEqual(p[1:], (48.0, 9.9, 9.0))
        self.assertIsNone(HomeAssistant._punkt({'last_updated': 'x', 'attributes': {}}))


if __name__ == '__main__':
    unittest.main()
