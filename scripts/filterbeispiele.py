"""Reproduzierbare Hörproben; verändert weder Originale noch Transkripte."""
import base64
import hashlib
import html
import json
import subprocess
import sys
from pathlib import Path
from hoervergleich_layout import compact

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rauschfilter import filterkette

OUT = ROOT / 'beispiele/filtervergleich'
DF = ROOT / 'tools/deepfilter/deep-filter'
MODEL = DF.parent / 'DeepFilterNet3_onnx.tar.gz'
SAMPLES = [
    ('01', '19. September · 0:40–1:05', '2026-09-19_215217_2026-09-19-215217.ogg', 40),
    ('02', '19. September · 2:40–3:05', '2026-09-19_215217_2026-09-19-215217.ogg', 160),
    ('03', '8. Oktober · 1:20–1:45', '2026-10-08_091950_2026-10-08-091950.ogg', 80),
]
VARIANTS = [('original', 'Original'), ('rnnoise', 'Bisheriger Filter'),
            ('deepfilter', 'DeepFilterNet3'), ('boost', 'DeepFilterNet3 + Stimme anheben')]
BOOST = 'dynaudnorm=f=250:g=15:p=0.9:m=4:r=0.15:t=0.008:b=1,alimiter=limit=0.95:level=false:latency=true'


def ff(source, target, *options):
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source),
                    *options, str(target)], check=True)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = {'model_sha256': hashlib.sha256(MODEL.read_bytes()).hexdigest(),
                'boost': BOOST, 'rnnoise': filterkette(), 'samples': SAMPLES}
    cards = []
    for ident, title, filename, start in SAMPLES:
        print('Erstelle', title, flush=True)
        source = ROOT / 'work' / filename
        raw = OUT / f'{ident}-original.wav'
        ff(source, raw, '-ss', str(start), '-t', '25', '-ac', '1', '-ar', '48000')
        enhanced_dir = OUT / 'df'
        enhanced_dir.mkdir(exist_ok=True)
        subprocess.run([str(DF), '-D', '-m', str(MODEL), '-o', str(enhanced_dir), str(raw)], check=True)
        enhanced = enhanced_dir / raw.name
        rows = []
        for key, label in VARIANTS:
            path = OUT / f'{ident}-{key}.mp3'
            inputs = enhanced if key in ('deepfilter', 'boost') else raw
            filters = ['apad', 'atrim=duration=25']
            if key == 'rnnoise': filters.insert(0, filterkette())
            if key == 'boost': filters.append(BOOST)
            ff(inputs, path, '-af', ','.join(filters), '-ac', '1', '-ar', '48000', '-b:a', '64k')
            rows.append(f'<label class="variant"><span>{html.escape(label)}</span><audio controls preload="none" data-variant="{key}" src="{path.name}"></audio></label>')
        cards.append(f'<section><h2>Hörprobe {ident}</h2><p>{html.escape(title)} · 25 Sekunden</p>{"".join(rows)}</section>')
    # Layout und Abspiellogik liefert allein compact(); Hinweise werden explizit übergeben.
    page = compact(''.join(cards), titel='Filtervergleich',
                   hinweis='Dieselben Stellen aus deinen Aufnahmen, jeweils in vier Varianten. Beim Wechsel startet '
                           'die neue Variante an derselben Stelle. „Stimme anheben“ ist absichtlich lauter: Achte darauf, '
                           'ob Wörter verständlicher werden und leise Stimmen natürlich bleiben. Die Lautstärke am Gerät '
                           'bitte gleich lassen. Originale und Transkripte wurden nicht verändert.')
    (OUT / 'index.html').write_text(page, encoding='utf-8')
    portable = page
    for path in OUT.glob('*.mp3'):
        encoded = base64.b64encode(path.read_bytes()).decode()
        portable = portable.replace(f'src="{path.name}"', f'src="data:audio/mpeg;base64,{encoded}"')
    (OUT / 'hoervergleich.html').write_text(portable, encoding='utf-8')
    (OUT / 'rezept.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Fertig:', OUT / 'index.html', flush=True)


if __name__ == '__main__':
    main()
