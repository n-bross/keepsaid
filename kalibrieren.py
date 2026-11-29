"""Probiert für die Sprechertrennung mehrere Ähnlichkeitsschwellen durch und zählt die Sprecher.

Hintergrund: Mit der Vorgabe 0.5 fand sherpa-onnx in einer 14-Minuten-Aufnahme 40 Sprecher — viel zu viele.
Die Schwelle bestimmt, ab welcher Unähnlichkeit zwei Stimmen als verschiedene Personen gelten: kleiner Wert
= mehr Sprecher. Dieses Skript zeigt, wie die Zahl über die Schwelle läuft, damit wir einen Wert wählen,
der zur Wirklichkeit passt.

    python kalibrieren.py <name-ohne-endung> [weitere ...]
"""

import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from worker_mac import (AUDIO_ENDUNGEN, WORK, holen, liste, log,  # noqa: E402
                        modelle_sicherstellen, nach_wav, zeit)

SCHWELLEN = [0.4, 0.5, 0.6, 0.7, 0.8, 0.9]


def laufen(samples: np.ndarray, seg: Path, emb: Path, schwelle: float) -> dict:
    import sherpa_onnx
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(seg))),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(emb)),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=schwelle),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    sd = sherpa_onnx.OfflineSpeakerDiarization(config)
    start = time.time()
    ergebnis = sd.process(samples).sort_by_start_time()
    anteile: dict[int, float] = {}
    for r in ergebnis:
        anteile[r.speaker] = anteile.get(r.speaker, 0.0) + (r.end - r.start)
    sortiert = sorted(anteile.values(), reverse=True)
    gesamt = sum(sortiert) or 1.0
    return {
        "schwelle": schwelle,
        "sprecher": len(sortiert),
        # Wie viele Sprecher tragen mindestens 5 % der Sprechzeit? Das ist die belastbarere Zahl.
        "sprecher_ueber_5prozent": sum(1 for x in sortiert if x / gesamt >= 0.05),
        "top5_anteile": [round(x / gesamt * 100, 1) for x in sortiert[:5]],
        "sekunden": round(time.time() - start, 1),
    }


def audio_dateien(dateien: list[str]) -> dict[str, list[str]]:
    """Name ohne Endung → alle passenden Audiodateien (mehrere = mehrdeutig)."""
    nach_name: dict[str, list[str]] = {}
    for f in dateien:
        if Path(f).suffix.lower() in AUDIO_ENDUNGEN:
            nach_name.setdefault(Path(f).stem, []).append(Path(f).name)
    return nach_name


def main() -> int:
    namen = sys.argv[1:]
    if not namen:
        print(__doc__)
        return 2
    seg, emb = modelle_sicherstellen()
    WORK.mkdir(parents=True, exist_ok=True)
    dateien = audio_dateien(liste("audio"))
    fehlend = 0

    # Eigenes Arbeitsverzeichnis je Lauf: kollidiert nicht mit worker_mac.py.
    with tempfile.TemporaryDirectory(prefix="kalibrieren.", dir=WORK) as tmp:
        for name in namen:
            treffer = dateien.get(name, [])
            if len(treffer) != 1:
                log(f"nicht gefunden: {name}" if not treffer
                    else f"mehrdeutig: {name} ({', '.join(sorted(treffer))}), übersprungen")
                fehlend += 1
                continue
            quelle, wav = Path(tmp) / treffer[0], Path(tmp) / f"{name}.16k.wav"
            try:
                holen(f"audio/{treffer[0]}", quelle)
                samples = nach_wav(quelle, wav)
                log(f"{name}: {zeit(len(samples) / 16000)} Audio")
                for schwelle in SCHWELLEN:
                    r = laufen(samples, seg, emb, schwelle)
                    log(f"  Schwelle {schwelle}: {r['sprecher']:3d} Sprecher "
                        f"({r['sprecher_ueber_5prozent']} über 5 % Redeanteil), "
                        f"Anteile {r['top5_anteile']}, {r['sekunden']}s")
            finally:
                quelle.unlink(missing_ok=True)
                wav.unlink(missing_ok=True)
    return 1 if fehlend else 0


if __name__ == "__main__":
    sys.exit(main())
