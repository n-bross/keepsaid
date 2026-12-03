"""Sprecherwechsel als lesbare Blöcke mit Rückverweisen auf Originalabschnitte."""
import bisect
import difflib
import hashlib
import json
import re

from aufteilung import BereichIndex


def sprecher_bei(start, ende, bereiche, fallback):
    scores = {}
    kandidaten = bereiche.ueberlappend(start, ende) if isinstance(bereiche, BereichIndex) else bereiche
    for b in kandidaten:
        overlap = min(ende, b['end']) - max(start, b['start'])
        if overlap > 0:
            scores[b['speaker']] = scores.get(b['speaker'], 0) + overlap
    return max(scores, key=lambda s: (scores[s], s == fallback)) if scores else fallback


# Größter Wortvergleich (alt × neu) im geänderten Mittelteil; darüber proportional verteilen.
DIFF_GRENZE = 200000


def wort_opcodes(alt, neu):
    """Opcodes wie SequenceMatcher, aber nur für den geänderten Mittelteil und begrenzt."""
    n = min(len(alt), len(neu))
    p = 0
    while p < n and alt[p] == neu[p]:
        p += 1
    q = 0
    while q < n - p and alt[-1-q] == neu[-1-q]:
        q += 1
    a_mitte, n_mitte = alt[p:len(alt)-q], neu[p:len(neu)-q]
    ops = [('equal', 0, p, 0, p)] if p else []
    if a_mitte and n_mitte and len(a_mitte) * len(n_mitte) <= DIFF_GRENZE:
        mitte = difflib.SequenceMatcher(None, a_mitte, n_mitte, autojunk=False).get_opcodes()
    elif a_mitte or n_mitte:
        tag = 'replace' if a_mitte and n_mitte else ('delete' if a_mitte else 'insert')
        mitte = [(tag, 0, len(a_mitte), 0, len(n_mitte))]
    else:
        mitte = []
    ops += [(tag, a+p, b+p, c+p, d+p) for tag, a, b, c, d in mitte]
    if q:
        ops.append(('equal', len(alt)-q, len(alt), len(neu)-q, len(neu)))
    return ops


def wortindex(ops, n, alt_anzahl, neu_anzahl):
    """Wortgrenze n der alten Wortliste auf die neue abbilden."""
    if n <= 0:
        return 0
    if n >= alt_anzahl:
        return neu_anzahl
    for tag, a, b, c, d in ops:
        if a <= n < b:
            return c+n-a if tag == 'equal' else c+round((n-a)*(d-c)/(b-a))
    return neu_anzahl


def sprecher_schnitte(s, words, bereiche, fallback):
    cuts = []
    if words:
        for w in words:
            speaker = sprecher_bei(w['start'], w['end'], bereiche, fallback)
            if not cuts or cuts[-1][1] != speaker:
                cuts.append((w['char_start'] if cuts else 0, speaker))
    else:
        cuts = [(0, sprecher_bei(s['start'], s['end'], bereiche, fallback))]
    return cuts


def schnitte_abbilden(cuts, alt_text, neu_text):
    """Sprechergrenzen des Originaltexts auf den korrigierten Text übertragen.

    Nach einer Korrektur passen oft nur noch einzelne Wörter zur ASR. Grenzen allein
    aus diesen Ankern würden ersetzten Text eines Sprechers dem nächsten zuschlagen."""
    alt = list(re.finditer(r'\S+', alt_text))
    neu = list(re.finditer(r'\S+', neu_text))
    starts = [m.start() for m in alt]
    ops = wort_opcodes([m.group() for m in alt], [m.group() for m in neu])
    result = []
    for pos, speaker in cuts:
        n = bisect.bisect_left(starts, pos)
        m = wortindex(ops, n, len(alt), len(neu)) if pos else 0
        neu_pos = neu[m].start() if m < len(neu) else len(neu_text)
        while result and result[-1][0] >= neu_pos:
            result.pop()  # Bereich ist im neuen Text leer.
        if not result or result[-1][1] != speaker:
            result.append((neu_pos if result else 0, speaker))
    return result


def bloecke(segmente, bereiche, namen, dauer, original_woerter=None):
    """original_woerter: Segment-ID -> Wortanker des unkorrigierten Texts (optional)."""
    bereich_index = bereiche if isinstance(bereiche, BereichIndex) else BereichIndex(bereiche)
    result = []
    for s in segmente:
        if not s['text'].strip():
            continue
        words = s.get('words') or []
        fallback = s.get('speaker') or '__unzugeordnet__'
        alt_words = (original_woerter or {}).get(s['id'])
        if s.get('korrigiert') and alt_words and isinstance(s.get('original'), str):
            cuts = schnitte_abbilden(sprecher_schnitte(s, alt_words, bereich_index, fallback), s['original'], s['text'])
        else:
            cuts = sprecher_schnitte(s, words, bereich_index, fallback)
        for j, (a, speaker) in enumerate(cuts):
            b = cuts[j+1][0] if j+1 < len(cuts) else len(s['text'])
            raw = s['text'][a:b]
            if not raw.strip():
                continue
            leading = len(raw) - len(raw.lstrip())
            a += leading
            b = a + len(raw.strip())
            text = s['text'][a:b]
            ws = [{**w, 'char_start': w['char_start']-a, 'char_end': w['char_end']-a}
                  for w in words if a <= w['char_start'] < b]
            start = ws[0]['start'] if ws else (s['start'] if 0 <= s['start'] < dauer else None)
            end = ws[-1]['end'] if ws else min(s['end'], dauer)
            name = namen.get(speaker)
            identity = 'name:'+name.strip().casefold() if name else 'id:'+speaker
            part = {'segment': s['id'], 'char_start': a, 'char_end': b, 'text': text}
            if result and result[-1]['identity'] == identity:
                block = result[-1]
                offset = len(block['text']) + 1
                block['text'] += ' ' + text
                block['words'].extend({**w, 'char_start': w['char_start']+offset,
                                      'char_end': w['char_end']+offset} for w in ws)
                block['parts'].append(part)
                block['end'] = max(block['end'], end)
                if block['start'] is None:
                    block['start'] = start
                if speaker not in block['speaker_ids']:
                    block['speaker_ids'].append(speaker)
                block['korrigiert'] |= s['korrigiert']
            else:
                result.append({'id': f"b-{s['id']}-{a}", 'identity': identity, 'speaker_ids': [speaker],
                               'text': text, 'words': ws, 'start': start, 'end': end,
                               'parts': [part], 'korrigiert': s['korrigiert']})
    for block in result:
        if block['words']:
            block['start'] = block['words'][0]['start']
        block['version'] = hashlib.sha256(json.dumps([block['identity'],block['parts']],sort_keys=True).encode()).hexdigest()
        block['playback_start'] = block['start']
        block['playback_end'] = block['end']
        block['bereiche'] = [{'speaker': sp, 'start': block['start'], 'end': block['end']} for sp in block['speaker_ids']]
        block['original'] = block['text']
        block['wortanzahl'] = len(block['text'].split())
        block['source_segment'] = block['parts'][0]['segment']
    return result


def text_verteilen(block, neu, segmente):
    """Änderungen auf Quellspannen verteilen; andere Sprecher unverändert lassen.

    Teile eines Blocks sind eigenständige Originalabschnitte. Der Leerraum zwischen ihnen
    ist nur Darstellung (immer ein Leerzeichen) und wird bewusst nicht gespeichert:
    Leerraum am Anfang/Ende jedes Teils wird abgeschnitten, innerhalb bleibt er erhalten."""
    if not isinstance(neu, str) or len(neu) > 100000:
        raise ValueError('Text darf höchstens 100.000 Zeichen enthalten.')
    parts = block['parts']
    if len(parts) == 1:
        # Ein Teil: kein Wortvergleich nötig, der ganze Text gehört zu dieser Spanne.
        part = parts[0]
        s = segmente[part['segment']]
        value = s['text'][:part['char_start']] + neu.strip() + s['text'][part['char_end']:]
        return [(part['segment'], s['original'], value)]
    old = list(re.finditer(r'\S+', block['text']))
    new = list(re.finditer(r'\S+', neu))
    ops = wort_opcodes([m.group() for m in old], [m.group() for m in new])
    def boundary(n):
        return wortindex(ops, n, len(old), len(new))
    edits, count = {}, 0
    for i, part in enumerate(parts):
        first = boundary(count)
        count += len(part['text'].split())
        last = boundary(count) if i+1 < len(parts) else len(new)
        a = new[first].start() if first < len(new) else len(neu)
        b = new[last].start() if last < len(new) else len(neu)
        replacement = neu[a:b].rstrip()
        edits.setdefault(part['segment'], []).append((part['char_start'], part['char_end'], replacement))
    result = []
    for index, changes in edits.items():
        s = segmente[index]
        value = s['text']
        for a, b, replacement in sorted(changes, reverse=True):
            value = value[:a] + replacement + value[b:]
        result.append((index, s['original'], value))
    return result
