"""Import externer Audiodateien und Transkripte (z.B. Meetings) in das beschreibbare State-Verzeichnis."""
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ENDUNGEN = {'.ogg', '.opus', '.m4a', '.mp3', '.wav', '.flac', '.aac', '.mp4'}
MAX_AUDIO_BYTES = 512 * 1024 * 1024  # 512 MB


def _slug(wert, fallback='aufnahme', max_len=60):
    text = str(wert or '').strip().lower()
    for alt, neu in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        text = text.replace(alt, neu)
    text = re.sub(r'[^a-z0-9_-]+', '-', text).strip('-_')
    return (text[:max_len].strip('-_') or fallback)


def _zeit_sekunden(text):
    """Parst HH:MM:SS,mmm oder MM:SS.mmm in Sekunden."""
    m = re.fullmatch(r'(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?', text.strip())
    if not m:
        return None
    h = int(m.group(1) or 0)
    mi = int(m.group(2))
    s = int(m.group(3))
    ms_raw = m.group(4) or '0'
    ms = int(ms_raw.ljust(3, '0'))
    return round(h * 3600 + mi * 60 + s + ms / 1000.0, 3)


def _extrahiere_sprecher_zeile(text):
    """Erkennt Muster wie 'Max: Hallo' oder '**Anna:** Text' oder '<v Max>Hallo'."""
    t = text.strip()
    m_vtt = re.match(r'^<v\s+([^>]+)>\s*(.+)$', t, re.DOTALL)
    if m_vtt:
        return m_vtt.group(1).strip(), re.sub(r'</v>\s*$', '', m_vtt.group(2)).strip()
    m_md = re.match(r'^\*\*([^*\n]{1,60})\*\*\s*:\s*(.+)$', t, re.DOTALL)
    if m_md:
        return m_md.group(1).strip(), m_md.group(2).strip()
    m_plain = re.match(r'^([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß0-9 ._-]{0,45})\s*:\s+(.+)$', t, re.DOTALL)
    if m_plain:
        kandidat = m_plain.group(1).strip()
        # Keine URLs oder Zeitstempel als Sprecher fehlinterpretieren.
        if kandidat.lower() not in {'http', 'https', 'note', 'hinweis', 'datum', 'titel'}:
            return kandidat, m_plain.group(2).strip()
    return None, t


def parse_transkript(inhalt, dateiname='', dauer=None):
    """Parst JSON, SRT, VTT oder Klartext/Markdown in Keepsaid-Segmente + Sprecherliste.

    Gibt (segmente, sprecher_segmente, sprecher_namen) zurück.
    """
    raw = (inhalt or '').strip()
    if not raw:
        return [], [], {}
    endung = Path(dateiname or '').suffix.lower()
    eintraege = []

    # 1. JSON (Keepsaid, Whisper oder Liste von Segment-Objekten)
    if endung == '.json' or raw.startswith('{') or raw.startswith('['):
        try:
            data = json.loads(raw)
            roh_seg = data.get('segments') if isinstance(data, dict) else (data if isinstance(data, list) else None)
            if isinstance(roh_seg, list):
                for idx, s in enumerate(roh_seg):
                    if not isinstance(s, dict):
                        continue
                    txt = str(s.get('text') or '').strip()
                    if not txt:
                        continue
                    a = s.get('start')
                    b = s.get('end')
                    start = float(a) if isinstance(a, (int, float)) and math.isfinite(a) and a >= 0 else idx * 5.0
                    end = float(b) if isinstance(b, (int, float)) and math.isfinite(b) and b > start else start + max(1.0, len(txt.split()) * 0.45)
                    sp = s.get('speaker_name') or s.get('speaker')
                    sp = str(sp).strip() if sp else None
                    words = s.get('words') if isinstance(s.get('words'), list) else None
                    eintraege.append({'start': round(start, 3), 'end': round(end, 3), 'text': txt, 'speaker_raw': sp, 'words': words})
        except (ValueError, TypeError):
            eintraege = []

    # 2. SRT / WebVTT
    if not eintraege and (endung in {'.srt', '.vtt'} or '-->' in raw):
        blocks = re.split(r'\r?\n\s*\r?\n', raw)
        for blk in blocks:
            lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if not lines or lines[0].upper().startswith('WEBVTT'):
                continue
            time_idx = next((i for i, ln in enumerate(lines) if '-->' in ln), None)
            if time_idx is None:
                continue
            parts = lines[time_idx].split('-->')
            if len(parts) != 2:
                continue
            a = _zeit_sekunden(parts[0].strip().split()[0])
            b = _zeit_sekunden(parts[1].strip().split()[0])
            text_lines = ' '.join(lines[time_idx + 1:]).strip()
            if a is None or b is None or not text_lines:
                continue
            if b <= a:
                b = a + 1.0
            sp, clean = _extrahiere_sprecher_zeile(text_lines)
            if clean:
                eintraege.append({'start': a, 'end': b, 'text': clean, 'speaker_raw': sp})

    # 3. Klartext / Markdown (optional mit [MM:SS] oder Speaker: Text)
    if not eintraege:
        cursor = 0.0
        for line in raw.splitlines():
            ln = line.strip()
            if not ln or ln.startswith('#'):
                continue
            m_ts = re.match(r'^\[(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)\]\s*(.+)$', ln)
            ts = None
            if m_ts:
                ts = _zeit_sekunden(m_ts.group(1))
                ln = m_ts.group(2).strip()
            sp, clean = _extrahiere_sprecher_zeile(ln)
            if not clean:
                continue
            start = ts if ts is not None else cursor
            if eintraege and ts is not None and eintraege[-1]['end'] > start:
                eintraege[-1]['end'] = max(eintraege[-1]['start'] + 0.2, start)
            est = max(1.0, round(len(clean.split()) * 0.45, 2))
            end = round(start + est, 3)
            cursor = end
            eintraege.append({'start': round(start, 3), 'end': end, 'text': clean, 'speaker_raw': sp})

    if not eintraege:
        return [], [], {}

    # Sprecher auf stabile speaker1, speaker2, ... abbilden und Klarnamen merken.
    speaker_to_id = {}
    speaker_namen = {}
    segmente = []
    bereiche = []
    for item in eintraege:
        raw_sp = item.get('speaker_raw')
        if raw_sp:
            key_cf = raw_sp.casefold()
            if key_cf not in speaker_to_id:
                sid = f'speaker{len(speaker_to_id) + 1}'
                speaker_to_id[key_cf] = sid
                if not re.fullmatch(r'speaker\d+', raw_sp, re.IGNORECASE):
                    speaker_namen[sid] = raw_sp
            sid = speaker_to_id[key_cf]
        else:
            sid = 'speaker1'
        seg = {'start': item['start'], 'end': item['end'], 'speaker': sid, 'text': item['text']}
        if item.get('words'):
            seg['words'] = item['words']
        segmente.append(seg)
        bereiche.append({'start': item['start'], 'end': item['end'], 'speaker': sid})

    if dauer and dauer > 0:
        for s in segmente:
            s['start'] = min(s['start'], max(0.0, dauer - 0.1))
            s['end'] = min(max(s['end'], s['start'] + 0.1), dauer)
        for b in bereiche:
            b['start'] = min(b['start'], max(0.0, dauer - 0.1))
            b['end'] = min(max(b['end'], b['start'] + 0.1), dauer)
    return segmente, bereiche, speaker_namen


def audio_dauer(pfad):
    try:
        wert = float(subprocess.check_output(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(pfad)],
            timeout=30, stderr=subprocess.DEVNULL,
        ))
        return wert if math.isfinite(wert) and wert > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def parse_multipart_stream(rfile, content_type, content_length, temp_dir):
    """Streamt multipart/form-data direkt auf Platte, damit große Audios wenig RAM brauchen."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type or '', re.IGNORECASE)
    if not m:
        raise ValueError('Multipart-Boundary fehlt.')
    boundary = (m.group(1) or m.group(2)).encode('ascii')
    delim = b'--' + boundary
    if content_length <= 0 or content_length > MAX_AUDIO_BYTES + 10 * 1024 * 1024:
        raise ValueError('Upload-Größe ungültig oder größer als 512 MB.')

    # Robustes Streaming über temporäre Rohdatei + Offset-Zerlegung (konstanter RAM-Verbrauch).
    raw_path = Path(temp_dir) / 'upload.raw'
    remaining = content_length
    with raw_path.open('wb') as out:
        while remaining > 0:
            chunk = rfile.read(min(remaining, 65536))
            if not chunk:
                break
            out.write(chunk)
            remaining -= len(chunk)

    felder = {}
    dateien = {}
    # Grenzen suchen ohne gesamte Datei in den RAM zu laden
    data_size = raw_path.stat().st_size
    buf_size = 256 * 1024
    overlap = len(delim) + 16
    positions = []
    with raw_path.open('rb') as f:
        offset = 0
        tail = b''
        while True:
            chunk = f.read(buf_size)
            if not chunk:
                break
            window = tail + chunk
            win_start = offset - len(tail)
            pos = 0
            while True:
                idx = window.find(delim, pos)
                if idx < 0:
                    break
                abs_pos = win_start + idx
                if not positions or abs_pos > positions[-1]:
                    positions.append(abs_pos)
                pos = idx + len(delim)
            offset += len(chunk)
            tail = window[-overlap:] if len(window) > overlap else window

    with raw_path.open('rb') as f:
        for i in range(len(positions) - 1):
            start = positions[i] + len(delim)
            end = positions[i + 1]
            f.seek(start)
            prefix = f.read(min(2, end - start))
            if prefix == b'--':
                break
            if prefix == b'\r\n':
                start += 2
            elif prefix.startswith(b'\n'):
                start += 1
            f.seek(start)
            head_chunk = f.read(min(8192, max(0, end - start)))
            sep = head_chunk.find(b'\r\n\r\n')
            sep_len = 4
            if sep < 0:
                sep = head_chunk.find(b'\n\n')
                sep_len = 2
            if sep < 0:
                continue
            header_text = head_chunk[:sep].decode('utf-8', errors='replace')
            body_start = start + sep + sep_len
            body_end = end
            if body_end >= body_start + 2:
                f.seek(body_end - 2)
                if f.read(2) == b'\r\n':
                    body_end -= 2
            elif body_end >= body_start + 1:
                f.seek(body_end - 1)
                if f.read(1) == b'\n':
                    body_end -= 1
            disp = ''
            for hline in header_text.splitlines():
                if hline.lower().startswith('content-disposition:'):
                    disp = hline
                    break
            m_name = re.search(r'name="([^"]+)"', disp)
            if not m_name:
                continue
            field_name = m_name.group(1)
            m_file = re.search(r'filename="([^"]*)"', disp)
            body_len = max(0, body_end - body_start)
            if m_file is not None:
                orig_name = Path(m_file.group(1)).name
                if not orig_name or body_len == 0:
                    continue
                target = Path(temp_dir) / f'part_{i}_{_slug(Path(orig_name).stem, "file")}{Path(orig_name).suffix.lower()}'
                f.seek(body_start)
                left = body_len
                with target.open('wb') as dst:
                    while left > 0:
                        blk = f.read(min(left, 65536))
                        if not blk:
                            break
                        dst.write(blk)
                        left -= len(blk)
                dateien[field_name] = {'pfad': target, 'dateiname': orig_name, 'groesse': body_len}
            else:
                if body_len <= 20 * 1024 * 1024:
                    f.seek(body_start)
                    felder[field_name] = f.read(body_len).decode('utf-8', errors='replace')
    raw_path.unlink(missing_ok=True)
    return felder, dateien


class ImportAblage:
    """Verwaltet importierte Aufnahmen und Transkripte im beschreibbaren State-Ordner."""

    def __init__(self, ordner):
        self.ordner = Path(ordner)

    def _ordner_bereit(self):
        for sub in ('audio', 'transkripte', 'stimmprofile'):
            (self.ordner / sub).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomar_schreiben(ziel, daten):
        ziel = Path(ziel)
        ziel.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=ziel.parent, prefix='.' + ziel.name + '.')
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(daten if isinstance(daten, bytes) else daten.encode('utf-8'))
            os.replace(temp, ziel)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise

    def eindeutiger_name(self, titel='', dateiname='', aufgenommen=None, vorhanden=None):
        vorhanden = set(vorhanden or ())
        jetzt = datetime.datetime.now()
        if aufgenommen:
            try:
                raw = str(aufgenommen).strip()
                if raw.endswith('Z'):
                    raw = raw[:-1] + '+00:00'
                jetzt = datetime.datetime.fromisoformat(raw)
            except ValueError:
                pass
        prefix = jetzt.strftime('%Y-%m-%d_%H%M')
        basis_slug = _slug(titel or Path(dateiname).stem, fallback='import', max_len=48)
        kandidat = f'{prefix}_{basis_slug}'
        nr = 2
        while (
            kandidat in vorhanden
            or (self.ordner / 'stimmprofile' / f'{kandidat}.stimmen.json').exists()
        ):
            kandidat = f'{prefix}_{basis_slug}-{nr}'
            nr += 1
        return kandidat

    def importieren(
        self,
        *,
        titel='',
        aufgenommen=None,
        quelle='import',
        audio_pfad=None,
        audio_dateiname='',
        transkript_text='',
        transkript_dateiname='',
        vorhanden=None,
    ):
        """Importiert Audio, Transkript oder beides atomar in Keepsaid."""
        has_audio = audio_pfad is not None and Path(audio_pfad).is_file()
        has_text = bool((transkript_text or '').strip())
        if not has_audio and not has_text:
            raise ValueError('Bitte eine Audiodatei oder ein Transkript angeben.')

        audio_ext = ''
        if has_audio:
            audio_ext = Path(audio_dateiname or str(audio_pfad)).suffix.lower()
            if audio_ext not in ENDUNGEN:
                raise ValueError(f'Nicht unterstütztes Audioformat ({audio_ext or "ohne Endung"}). Erlaubt: {", ".join(sorted(ENDUNGEN))}.')

        self._ordner_bereit()
        name = self.eindeutiger_name(
            titel=titel,
            dateiname=audio_dateiname or transkript_dateiname,
            aufgenommen=aufgenommen,
            vorhanden=vorhanden,
        )
        sauberer_titel = (titel or '').strip() or Path(audio_dateiname or transkript_dateiname).stem.replace('_', ' ').replace('-', ' ').strip() or name
        recorded_at = (aufgenommen or '').strip() or datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

        dauer = None
        ziel_audio = None
        if has_audio:
            ziel_audio = self.ordner / 'audio' / f'{name}{audio_ext}'
            temp_audio = self.ordner / 'audio' / f'.{name}{audio_ext}.partial'
            try:
                shutil.copy2(audio_pfad, temp_audio)
                os.replace(temp_audio, ziel_audio)
            except BaseException:
                temp_audio.unlink(missing_ok=True)
                raise
            dauer = audio_dauer(ziel_audio)

        segmente, bereiche, sprecher_namen = parse_transkript(
            transkript_text,
            dateiname=transkript_dateiname,
            dauer=dauer,
        )
        if dauer is None and segmente:
            dauer = max(s['end'] for s in segmente)

        meta = {
            'title': sauberer_titel,
            'recorded_at': recorded_at,
            'source': (quelle or 'import').strip()[:80],
            'imported_at': datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S'),
            'has_audio': has_audio,
        }
        if dauer and dauer > 0:
            meta['audio_duration'] = round(dauer * 1000)

        transkript_json = {
            'titel': sauberer_titel,
            'quelle': meta['source'],
            'audio_sekunden': round(dauer, 3) if dauer else None,
            'segments': segmente,
            'sprecher_segmente': bereiche,
        }
        sprecher_ids = list(dict.fromkeys([b['speaker'] for b in bereiche])) or ['speaker1']
        profil_json = {
            'name': name,
            'modell': 'import',
            'sprecher': {
                sid: {
                    'sekunden_gesamt': round(sum(b['end'] - b['start'] for b in bereiche if b['speaker'] == sid), 2),
                    'name': sprecher_namen.get(sid),
                }
                for sid in sprecher_ids
            },
        }

        self._atomar_schreiben(self.ordner / 'audio' / f'{name}.json', json.dumps(meta, ensure_ascii=False))
        self._atomar_schreiben(self.ordner / 'transkripte' / f'{name}.gruendlich.json', json.dumps(transkript_json, ensure_ascii=False))
        self._atomar_schreiben(self.ordner / 'stimmprofile' / f'{name}.stimmen.json', json.dumps(profil_json, ensure_ascii=False))

        return {
            'name': name,
            'titel': sauberer_titel,
            'aufgenommen': recorded_at,
            'quelle': meta['source'],
            'hat_audio': has_audio,
            'audio_datei': ziel_audio.name if ziel_audio else None,
            'audio_pfad': str(ziel_audio) if ziel_audio else None,
            'dauer': dauer,
            'segmente': len(segmente),
            'sprecher_namen': sprecher_namen,
        }
