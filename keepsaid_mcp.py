"""MCP-Server (stdio), mit dem eine KI das Keepsaid-Archiv durchsuchen und lesen kann.

Nur lesend. Spricht mit der Review-API (KEEPSAID_REVIEW_URL, z.B. der NAS-Seite).
Einbinden, z.B. in Claude Code:
    claude mcp add keepsaid -- python3 /pfad/zu/keepsaid_mcp.py
"""
import json
import sys
import urllib.parse
import urllib.request

from keepsaid_config import env, DEFAULT_SHARE

BASIS = (env('REVIEW_URL') or DEFAULT_SHARE + '/review/').rstrip('/') + '/'

TOOLS = [
    {
        'name': 'suchen',
        'description': 'Durchsucht alle Aufnahmen (korrigierte Transkripte mit Sprechernamen und Titel). '
                       'Alle Suchwörter müssen in einer Aufnahme vorkommen. Liefert passende Zeilen mit Zeitmarke '
                       '[Sekunden] und Sprecher. Ohne Suchwörter: Aufnahmen nach Filtern auflisten (neueste zuerst).',
        'inputSchema': {'type': 'object', 'properties': {
            'anfrage': {'type': 'string', 'description': 'Suchwörter, z.B. "Urlaub Italien"'},
            'kategorie': {'type': 'string', 'description': 'Nur diese Kategorie, z.B. "Therapie"'},
            'person': {'type': 'string', 'description': 'Nur Aufnahmen, in denen diese Person spricht'},
            'von': {'type': 'string', 'description': 'Frühestes Datum JJJJ-MM-TT'},
            'bis': {'type': 'string', 'description': 'Spätestes Datum JJJJ-MM-TT'},
            'limit': {'type': 'integer', 'description': 'Maximale Anzahl Aufnahmen (Standard 20)'},
        }},
    },
    {
        'name': 'aufnahme_lesen',
        'description': 'Vollständiges Transkript einer Aufnahme mit Sprechern und Zeitmarken, dazu '
                       'Titel, Datum, Kategorie und eine vorhandene Zusammenfassung.',
        'inputSchema': {'type': 'object', 'required': ['name'], 'properties': {
            'name': {'type': 'string', 'description': 'Aufnahme-ID aus "suchen" oder "aufnahmen_auflisten"'},
            'ab_zeichen': {'type': 'integer', 'description': 'Bei langen Texten: ab diesem Zeichen weiterlesen'},
        }},
    },
    {
        'name': 'aufnahmen_auflisten',
        'description': 'Listet Aufnahmen mit Titel, Datum, Dauer und Kategorie (neueste zuerst), optional gefiltert.',
        'inputSchema': {'type': 'object', 'properties': {
            'kategorie': {'type': 'string'}, 'von': {'type': 'string'}, 'bis': {'type': 'string'},
            'limit': {'type': 'integer', 'description': 'Standard 50'},
        }},
    },
    {
        'name': 'personen',
        'description': 'Alle bekannten Personen mit der Anzahl ihrer Aufnahmen.',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
]

SEITE = 60000  # Zeichen pro Antwort, damit lange Aufnahmen das Kontextfenster nicht sprengen.


def api(pfad, **params):
    params = {k: v for k, v in params.items() if v not in (None, '')}
    url = BASIS + pfad + ('?' + urllib.parse.urlencode(params) if params else '')
    with urllib.request.urlopen(url, timeout=300) as r:
        return json.load(r)


def datum(e):
    return (e.get('aufgenommen') or e['name'])[:16].replace('T', ' ')


def werkzeug(name, a):
    if name == 'suchen':
        d = api('api/suche', q=a.get('anfrage'), kategorie=a.get('kategorie'), person=a.get('person'),
                von=a.get('von'), bis=a.get('bis'), limit=a.get('limit') or 20)
        if not d['ergebnisse']:
            return 'Keine passende Aufnahme gefunden.'
        teile = [f"{d['gesamt']} Aufnahmen gefunden" + (f", zeige {len(d['ergebnisse'])}" if d['gesamt'] > len(d['ergebnisse']) else '') + '.']
        for r in d['ergebnisse']:
            kopf = f"\n## {r['titel']}\nID: {r['name']} · {datum(r)}"
            if r.get('kategorie'):
                kopf += f" · Kategorie: {r['kategorie']}"
            if r.get('personen'):
                kopf += f" · Personen: {', '.join(r['personen'])}"
            teile.append(kopf)
            teile += [f'- {z}' for z in r['treffer']]
            if r['trefferzahl'] > len(r['treffer']):
                teile.append(f"- … {r['trefferzahl'] - len(r['treffer'])} weitere Treffer (aufnahme_lesen)")
        return '\n'.join(teile)
    if name == 'aufnahme_lesen':
        d = api('api/volltext', name=a['name'])
        start = max(0, int(a.get('ab_zeichen') or 0))
        text = d['text'][start:start + SEITE]
        kopf = [f"# {d['titel']}", f"ID: {d['name']} · {datum(d)}"]
        if d.get('kategorie'):
            kopf.append(f"Kategorie: {d['kategorie']}")
        if d.get('personen'):
            kopf.append(f"Personen: {', '.join(d['personen'])}")
        if d.get('zusammenfassung') and not start:
            kopf += ['', '## Zusammenfassung', d['zusammenfassung']]
        kopf += ['', '## Transkript (Zeitmarken in Sekunden)', text]
        if start + SEITE < len(d['text']):
            kopf.append(f"\n[Gekürzt. Weiter mit ab_zeichen={start + SEITE} von {len(d['text'])}.]")
        return '\n'.join(kopf)
    if name == 'aufnahmen_auflisten':
        liste = api('api/aufnahmen')['aufnahmen']
        k, von, bis = a.get('kategorie'), a.get('von'), a.get('bis')
        liste = [e for e in liste if (not k or (e.get('kategorie') or '').casefold() == k.casefold())
                 and (not von or datum(e)[:10] >= von) and (not bis or datum(e)[:10] <= bis)]
        liste.sort(key=datum, reverse=True)
        zeilen = [f"{len(liste)} Aufnahmen."]
        for e in liste[:a.get('limit') or 50]:
            dauer = f" · {round(e['dauer'] / 60)} min" if e.get('dauer') else ''
            zeilen.append(f"- {datum(e)}{dauer} · {e.get('titel')}" + (f" [{e['kategorie']}]" if e.get('kategorie') else '') + f" (ID: {e['name']})")
        return '\n'.join(zeilen)
    if name == 'personen':
        return '\n'.join(f"- {p['name']}: {len(p['aufnahmen'])} Aufnahmen" for p in api('api/personen')['personen']) or 'Noch keine Personen benannt.'
    raise ValueError(f'Unbekanntes Werkzeug: {name}')


class UngueltigeParameter(ValueError):
    pass


def parameter(nachricht):
    p = nachricht.get('params') or {}
    if not isinstance(p, dict):
        raise UngueltigeParameter('params muss ein Objekt sein')
    return p


def antwort(nachricht):
    methode, mid = nachricht.get('method'), nachricht.get('id')
    if methode == 'initialize':
        version = parameter(nachricht).get('protocolVersion') or '2025-06-18'
        return {'protocolVersion': version, 'capabilities': {'tools': {}},
                'serverInfo': {'name': 'keepsaid', 'version': '1.0'},
                'instructions': 'Persönliches Audioarchiv (transkribierte Gespräche, Therapie, Meetings). '
                                'Erst mit "suchen" Aufnahmen finden, dann mit "aufnahme_lesen" Details lesen.'}
    if methode == 'tools/list':
        return {'tools': TOOLS}
    if methode == 'tools/call':
        p = parameter(nachricht)
        try:
            text, fehler = werkzeug(p.get('name'), p.get('arguments') or {}), False
        except Exception as e:
            text, fehler = f'Fehler: {e}', True
        return {'content': [{'type': 'text', 'text': text}], 'isError': fehler}
    if methode == 'ping':
        return {}
    if mid is not None:
        raise LookupError(methode)
    return None


def main():
    for zeile in sys.stdin:
        if not zeile.strip():
            continue
        try:
            nachricht = json.loads(zeile)
        except ValueError:
            continue
        if not isinstance(nachricht, dict):
            fehler = {'code': -32600, 'message': 'Ungültige Anfrage: JSON-Objekt erwartet'}
            aus = {'jsonrpc': '2.0', 'id': None, 'error': fehler}
        else:
            mid = nachricht.get('id')
            try:
                ergebnis = antwort(nachricht)
                if mid is None:
                    continue
                aus = {'jsonrpc': '2.0', 'id': mid, 'result': ergebnis}
            except LookupError as e:
                aus = {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32601, 'message': f'Methode unbekannt: {e}'}}
            except UngueltigeParameter as e:
                if mid is None:
                    continue
                aus = {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32602, 'message': f'Ungültige Parameter: {e}'}}
        sys.stdout.write(json.dumps(aus, ensure_ascii=False) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
