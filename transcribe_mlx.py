"""Transkribiert eine Aufnahme vom soundcore-Share auf einem Mac mit Apple-Chip (mlx-whisper oder Groq).

Wird vom Server angestoßen und liegt dort unter /srv/projects/soundcore-export/worker/. Auf dem Mac läuft es
im venv von ~/Programming/soundcore-worker. Zugriff auf den Share über die Tailscale-Identität, ohne Passwort.

    python transcribe_mlx.py --stufe schnell 2026-09-19_215217_2026-09-19-215217

Ergebnis auf dem Share unter transkripte/:
    <name>.<stufe>.json   Segmente mit Zeitstempeln + Messwerte
    <name>.<stufe>.md     lesbares Transkript
Die letzte Zeile der Ausgabe ist eine JSON-Zusammenfassung für den Server.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

from keepsaid_config import env, DEFAULT_SHARE
from wortzeiten import neue_segmente
from rauschfilter import wav_bereinigen, VERSION as RAUSCHFILTER_VERSION

SHARE = env("SHARE_URL", DEFAULT_SHARE)

MODELLE = {
    "schnell": "mlx-community/whisper-large-v3-turbo",
    "gruendlich": "mlx-community/whisper-large-v3-mlx",
}
GROQ_MODELLE = {
    "schnell": "whisper-large-v3-turbo",
    "gruendlich": "whisper-large-v3",
}

WORK = Path(__file__).resolve().parent / "work"
# .env lädt bereits keepsaid_config beim Import.


def curl(*args: str) -> None:
    subprocess.run(["curl", "-sSf", "--max-time", "900", *args], check=True)


def zeit(sekunden: float) -> str:
    s = int(sekunden)
    return f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}"


def wav_dauer(pfad: Path) -> float:
    with wave.open(str(pfad), "rb") as w:
        return w.getnframes() / w.getframerate()


def groq_transkribieren(audio: Path, stufe: str, groq_key: str):
    """Liefert (segmente, modell, rechenzeit) oder None, wenn auf MLX zurückgefallen werden soll."""
    groq_modell = GROQ_MODELLE.get(stufe, "whisper-large-v3-turbo")
    try:
        import groq
    except ImportError:
        print("Groq-Paket fehlt, wechsle zu mlx_whisper.", file=sys.stderr, flush=True)
        return None
    start = time.time()
    try:
        client = groq.Groq(api_key=groq_key)
        with open(audio, "rb") as f:
            res = client.audio.transcriptions.create(
                file=f,
                model=groq_modell,
                response_format="verbose_json",
                timestamp_granularities=["word", "segment"],
                language="de",
                temperature=0.0,
            )
    except (groq.APIError, OSError) as exc:
        # Nur Fehlertyp und Status nach stderr: die letzte stdout-Zeile bleibt maschinenlesbar.
        status = getattr(exc, "status_code", None)
        print(f"Groq fehlgeschlagen ({type(exc).__name__}{f', HTTP {status}' if status else ''}), "
              "wechsle zu mlx_whisper.", file=sys.stderr, flush=True)
        return None
    dauer = time.time() - start
    groq_segmente = getattr(res, "segments", None) or []
    return neue_segmente(groq_segmente, getattr(res, "words", None) or []), f"groq/{groq_modell}", dauer


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("name", help="Dateiname ohne Endung, wie in audio/")
    parser.add_argument("--stufe", choices=MODELLE, default="schnell")
    parser.add_argument("--endung", default=".ogg")
    parser.add_argument("--ohne-groq", action="store_true", help="Groq deaktivieren")
    args = parser.parse_args()

    WORK.mkdir(exist_ok=True)
    # Eigenes Arbeitsverzeichnis je Lauf, schon vor dem Download: Teil-Downloads, WAV und
    # Transkripte werden bei jedem Fehler mit entfernt.
    with tempfile.TemporaryDirectory(dir=WORK, prefix="transkribieren.") as tmp:
        arbeit = Path(tmp)
        quelle = arbeit / f"{args.name}{args.endung}"
        curl("-o", str(quelle), f"{SHARE}/audio/{args.name}{args.endung}")

        audio = arbeit / f"{args.name}.bereinigt.wav"
        wav_bereinigen(quelle, audio)
        dauer_audio = wav_dauer(audio)

        segmente = []
        genutztes_modell = MODELLE[args.stufe]
        dauer_rechnen = 0.0

        groq_key = os.environ.get("GROQ_API_KEY")
        groq_max_sek = float(os.environ.get("GROQ_MAX_SEKUNDEN", "600"))
        groq_max_mb = float(os.environ.get("GROQ_MAX_MB", "24"))
        dateigroesse_mb = audio.stat().st_size / (1024 * 1024)

        # Groq nur, wenn Dauer- und Größenlimit beide passen.
        ergebnis = None
        if groq_key and not args.ohne_groq and dateigroesse_mb <= groq_max_mb and dauer_audio <= groq_max_sek:
            ergebnis = groq_transkribieren(audio, args.stufe, groq_key)
        if ergebnis:
            segmente, genutztes_modell, dauer_rechnen = ergebnis

        if not segmente:
            import mlx_whisper
            start = time.time()
            result = mlx_whisper.transcribe(
                str(audio),
                path_or_hf_repo=MODELLE[args.stufe],
                language="de",
                # verhindert, dass sich Whisper nach Pausen in Wiederholungsschleifen verrennt
                condition_on_previous_text=False,
                word_timestamps=True,
            )
            dauer_rechnen = time.time() - start
            segmente = neue_segmente(result["segments"])
            genutztes_modell = MODELLE[args.stufe]

        summary = {
            "name": args.name,
            "stufe": args.stufe,
            "modell": genutztes_modell,
            "rauschfilter": RAUSCHFILTER_VERSION,
            "audio_sekunden": round(dauer_audio, 1),
            "rechen_sekunden": round(dauer_rechnen, 1),
            "faktor": round(dauer_rechnen / dauer_audio, 3) if dauer_audio else None,
            "segmente": len(segmente),
            "woerter": sum(len(s["text"].split()) for s in segmente),
            "erstellt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

        json_pfad = arbeit / f"{args.name}.{args.stufe}.json"
        md_pfad = arbeit / f"{args.name}.{args.stufe}.md"
        json_pfad.write_text(json.dumps({**summary, "segments": segmente}, ensure_ascii=False, indent=2), encoding="utf-8")
        zeilen = [f"# {args.name}", "", f"_Stufe: {args.stufe} · Modell: {genutztes_modell} · {summary['erstellt']}_", ""]
        zeilen += [f"**[{zeit(s['start'])}]** {s['text']}" for s in segmente]
        md_pfad.write_text("\n\n".join(zeilen) + "\n", encoding="utf-8")

        for pfad in (json_pfad, md_pfad):
            curl("-T", str(pfad), f"{SHARE}/transkripte/{pfad.name}?replace", "-o", "/dev/null")

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
