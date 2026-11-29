import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from hoervergleich_layout import compact, plain

AUDIO = '<label class="variant"><span>{}</span><audio controls src="{}.mp3"></audio></label>'


class LayoutTest(unittest.TestCase):
    def test_blockgrenze_erhaelt_datum(self):
        self.assertIn('Hörprobe 01 19. September', ' '.join(plain('<h2>Hörprobe 01</h2><p>19. September</p>').split()))
        page = compact('<section><h2>Hörprobe 01</h2><p>19. September · 0:40–1:05 · 25 Sekunden</p>'
                       + AUDIO.format('Original', 'a') + '</section>'
                       '<section><h2>Hörprobe 02</h2><p>19. September · 2:40–3:05</p>'
                       + AUDIO.format('Original', 'b') + '</section>')
        self.assertIn('<small class="clip-meta">19. September · 0:40–1:05</small>', page)
        self.assertIn('<small class="clip-meta">19. September · 2:40–3:05</small>', page)

    def test_statusabschnitt_und_seitendatum(self):
        page = compact('<h1>Sprachmodelle</h1><p>Hörprobe 3 · 8. Oktober · 0:00–0:30. Text.</p>'
                       '<section><h2>Original</h2>' + AUDIO.format('Original', 'o') + '</section>'
                       '<section><h2>SAM Audio · Zugang fehlt</h2><p>HTTP 401. <a href="https://x">Zugang</a>.</p></section>')
        self.assertIn('<small class="clip-meta">8. Oktober · 0:00–0:30</small>', page)
        self.assertIn('SAM Audio · Zugang fehlt', page)
        self.assertIn('<a href="https://x">Zugang</a>', page)
        self.assertEqual(page.count('<audio'), 1)

    def test_titel_und_hinweis(self):
        page = compact('<section>' + AUDIO.format('DeepFilterNet3 · mild (max. 6 dB)', 'm') + '</section>',
                       titel='Hörprobe 3', hinweis='Pegel <6 dB>')
        self.assertIn('<h1>Hörprobe 3</h1>', page)
        self.assertIn('Pegel &lt;6 dB&gt;', page)
        self.assertIn('mild (max. 6 dB)', page)


if __name__ == '__main__':
    unittest.main()
