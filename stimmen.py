"""Bestätigte Sprecherbeispiele und konservative, modellgebundene Namensvorschläge."""
import json
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

BASIS = Path(__file__).resolve().parent


class Konflikt(ValueError):
    """Gespeicherter Stand passt nicht mehr zur bearbeiteten Fassung (HTTP 409)."""


def normalisiert(vektor):
    if not isinstance(vektor, list) or not vektor:
        raise ValueError('Kein Stimmabdruck vorhanden.')
    v = [float(x) for x in vektor]
    norm = math.sqrt(sum(x*x for x in v))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError('Ungültiger Stimmabdruck.')
    return [x/norm for x in v]


def _file_sig(pfad):
    try:
        st = pfad.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class Stimmen:
    def __init__(self, pfad=None, referenzen=None):
        self.pfad = Path(pfad) if pfad else BASIS / 'review' / 'stimmen.sqlite3'
        self.pfad.parent.mkdir(parents=True, exist_ok=True)
        self.referenzen = Path(referenzen) if referenzen else BASIS / 'sprecher_profile.json'
        self._cache_lock = threading.Lock()
        self._version = 0
        self._vektor_cache = {}
        self._stats_cache = None
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('''CREATE TABLE IF NOT EXISTS beispiele (
                aufnahme TEXT, sprecher TEXT, modell TEXT, name TEXT,
                vektor TEXT, aktualisiert TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (aufnahme, sprecher, modell))''')

            db.execute('''CREATE TABLE IF NOT EXISTS textkorrekturen (
                aufnahme TEXT, transkript TEXT, segment INTEGER, original TEXT, text TEXT,
                PRIMARY KEY (aufnahme, transkript, segment))''')

            db.execute('''CREATE TABLE IF NOT EXISTS aufteilungen (
                id INTEGER PRIMARY KEY AUTOINCREMENT, aufnahme TEXT, transkript TEXT,
                modell TEXT, basis TEXT, quelle TEXT, ziel TEXT, start REAL, ende REAL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS manuelle_namen (
                aufnahme TEXT, sprecher TEXT, modell TEXT, name TEXT,
                PRIMARY KEY (aufnahme,sprecher,modell))''')
            db.execute('''CREATE TABLE IF NOT EXISTS lernsperren (
                aufnahme TEXT, sprecher TEXT, modell TEXT,
                PRIMARY KEY (aufnahme,sprecher,modell))''')
            db.execute('''CREATE TABLE IF NOT EXISTS mehrere_personen (
                aufnahme TEXT, sprecher TEXT, modell TEXT,
                aktualisiert TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (aufnahme,sprecher,modell))''')
            # art: 'mehrere' = gemischter Cluster, 'keine' = keine Person (Geräusch, Fernseher, egal).
            if 'art' not in {r[1] for r in db.execute('PRAGMA table_info(mehrere_personen)')}:
                db.execute("ALTER TABLE mehrere_personen ADD COLUMN art TEXT NOT NULL DEFAULT 'mehrere'")
            # Umbenennungen von Personen, die nur als Referenzstimme (sprecher_profile.json) existieren.
            db.execute('CREATE TABLE IF NOT EXISTS umbenennungen (alt TEXT PRIMARY KEY, neu TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS erkennung_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zeitpunkt TEXT DEFAULT CURRENT_TIMESTAMP,
                aufnahme TEXT, sprecher TEXT, modell TEXT, name TEXT,
                top1_name TEXT, top1_score REAL, top2_score REAL, abstand REAL,
                eindeutig INTEGER, treffer_top1 INTEGER, treffer_top3 INTEGER,
                treffer_eindeutig INTEGER, bekannte_beispiele INTEGER,
                bekannte_personen INTEGER, person_war_bekannt INTEGER)''')

    @contextmanager
    def db(self):
        """Transaktion wie `with sqlite3.connect()`, schließt die Verbindung danach aber sicher."""
        db = sqlite3.connect(self.pfad, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def _cache_sig(self):
        wal = self.pfad.with_name(self.pfad.name + '-wal')
        return (self._version, _file_sig(self.pfad), _file_sig(wal), _file_sig(self.referenzen))

    def _invalidate(self):
        with self._cache_lock:
            self._version += 1
            self._vektor_cache.clear()
            self._stats_cache = None

    def _seed_vektoren(self, modell):
        kandidaten = {}
        if self.referenzen.exists():
            try:
                seeds = json.loads(self.referenzen.read_text())
            except (OSError, ValueError):
                seeds = {}
            alias = self._umbenennungen()
            for name, p in seeds.items():
                name = alias.get(name, name)
                if isinstance(p, dict) and p.get('modell') == modell:
                    try:
                        kandidaten.setdefault(name, []).append((None, normalisiert(p.get('vektor'))))
                    except (ValueError, TypeError):
                        continue
        return kandidaten

    def _modell_vektoren(self, modell):
        sig = self._cache_sig()
        with self._cache_lock:
            cached = self._vektor_cache.get(modell)
            if cached and cached[0] == sig:
                return cached[1]
        kandidaten = self._seed_vektoren(modell)
        with self.db() as db:
            rows = db.execute(
                'SELECT aufnahme, sprecher, name, vektor FROM beispiele WHERE modell=?',
                (modell,),
            ).fetchall()
        for r in rows:
            try:
                vec = normalisiert(json.loads(r['vektor']))
            except (ValueError, TypeError):
                continue
            kandidaten.setdefault(r['name'], []).append(((r['aufnahme'], r['sprecher']), vec))
        with self._cache_lock:
            self._vektor_cache[modell] = (sig, kandidaten)
        return kandidaten

    @staticmethod
    def _score_kandidaten(v, kandidaten, ausschluss=None, limit=3):
        scores = []
        vlen = len(v)
        for name, eintraege in kandidaten.items():
            best = None
            for quelle_key, b in eintraege:
                if ausschluss and quelle_key == ausschluss:
                    continue
                if len(b) == vlen:
                    s = sum(a * x for a, x in zip(v, b))
                    if best is None or s > best:
                        best = s
            if best is not None:
                scores.append((best, name))
        scores.sort(reverse=True)
        ergebnis = []
        for i, (score, name) in enumerate(scores[:limit]):
            abstand = score - scores[1][0] if len(scores) > 1 else score
            ergebnis.append({'name': name, 'aehnlichkeit': round(score, 4),
                'eindeutig': i == 0 and score >= 0.75 and abstand >= 0.08})
        return ergebnis

    def bestaetigen(self, aufnahme, sprecher, modell, name, vektor):
        name = name.strip() if isinstance(name, str) else ''
        if not name or len(name) > 120:
            raise ValueError('Bitte einen Namen mit 1–120 Zeichen eingeben.')
        v = normalisiert(vektor)
        with self.db() as db:
            # Schreibsperre vor der Prüfung, sonst kann `aufteilen` dazwischen committen.
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM lernsperren WHERE aufnahme=? AND sprecher=? AND modell=?', (aufnahme,sprecher,modell)).fetchone():
                raise ValueError('Aufgeteilte Stimmen können nur manuell benannt werden.')
            vorher = db.execute(
                'SELECT name FROM beispiele WHERE aufnahme=? AND sprecher=? AND modell=?',
                (aufnahme, sprecher, modell),
            ).fetchone()
            if not vorher or vorher['name'].strip().casefold() != name.casefold():
                # Erkennungsqualität vor dem Speichern dieses neuen Beispiels protokollieren.
                kandidaten = self._seed_vektoren(modell)
                rows = db.execute(
                    'SELECT aufnahme, sprecher, name, vektor FROM beispiele WHERE modell=?',
                    (modell,),
                ).fetchall()
                bekannte_beispiele = 0
                for r in rows:
                    if (r['aufnahme'], r['sprecher']) == (aufnahme, sprecher):
                        continue
                    bekannte_beispiele += 1
                    try:
                        kandidaten.setdefault(r['name'], []).append(
                            ((r['aufnahme'], r['sprecher']), normalisiert(json.loads(r['vektor'])))
                        )
                    except (ValueError, TypeError):
                        continue
                bekannte_personen = len(kandidaten)
                ziel_cf = name.casefold()
                person_war_bekannt = int(any(k.strip().casefold() == ziel_cf for k in kandidaten))
                vorhersagen = self._score_kandidaten(v, kandidaten, ausschluss=(aufnahme, sprecher), limit=3)
                top1 = vorhersagen[0] if vorhersagen else None
                top2 = vorhersagen[1] if len(vorhersagen) > 1 else None
                top1_name = top1['name'] if top1 else None
                top1_score = top1['aehnlichkeit'] if top1 else None
                top2_score = top2['aehnlichkeit'] if top2 else None
                abstand = round(top1_score - top2_score, 4) if (top1_score is not None and top2_score is not None) else top1_score
                eindeutig = int(bool(top1 and top1['eindeutig']))
                treffer_top1 = int(bool(top1_name and top1_name.strip().casefold() == ziel_cf))
                treffer_top3 = int(any(p['name'].strip().casefold() == ziel_cf for p in vorhersagen))
                treffer_eindeutig = int(bool(eindeutig and treffer_top1))
                db.execute('''INSERT INTO erkennung_log (
                    aufnahme, sprecher, modell, name, top1_name, top1_score, top2_score,
                    abstand, eindeutig, treffer_top1, treffer_top3, treffer_eindeutig,
                    bekannte_beispiele, bekannte_personen, person_war_bekannt
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
                    aufnahme, sprecher, modell, name, top1_name, top1_score, top2_score,
                    abstand, eindeutig, treffer_top1, treffer_top3, treffer_eindeutig,
                    bekannte_beispiele, bekannte_personen, person_war_bekannt,
                ))
            db.execute('DELETE FROM mehrere_personen WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
            db.execute('''INSERT INTO beispiele (aufnahme,sprecher,modell,name,vektor)
                VALUES (?,?,?,?,?) ON CONFLICT(aufnahme,sprecher,modell) DO UPDATE SET
                name=excluded.name, vektor=excluded.vektor, aktualisiert=CURRENT_TIMESTAMP''',
                (aufnahme, sprecher, modell, name, json.dumps(v)))
        self._invalidate()

    def entfernen(self, aufnahme, sprecher, modell):
        with self.db() as db:
            db.execute('DELETE FROM manuelle_namen WHERE aufnahme=? AND sprecher=? AND modell=?', (aufnahme,sprecher,modell))
            db.execute('DELETE FROM beispiele WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
            db.execute('DELETE FROM mehrere_personen WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
        self._invalidate()

    def als_mehrere_markieren(self, aufnahme, sprecher, modell, art='mehrere'):
        """Markiert einen Cluster als gemischt bzw. als keine Person und sperrt den Abdruck."""
        if art not in ('mehrere', 'keine'):
            raise ValueError('Ungültige Markierung.')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM beispiele WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
            db.execute('DELETE FROM manuelle_namen WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
            db.execute('INSERT OR IGNORE INTO lernsperren VALUES (?,?,?)',
                       (aufnahme, sprecher, modell))
            db.execute('''INSERT INTO mehrere_personen (aufnahme, sprecher, modell, art)
                VALUES (?,?,?,?) ON CONFLICT(aufnahme, sprecher, modell) DO UPDATE SET
                aktualisiert=CURRENT_TIMESTAMP, art=excluded.art''', (aufnahme, sprecher, modell, art))
        self._invalidate()

    def mehrere_aufheben(self, aufnahme, sprecher, modell):
        with self.db() as db:
            db.execute('DELETE FROM mehrere_personen WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
        self._invalidate()

    def mehrere_personen(self, aufnahme, modell):
        with self.db() as db:
            return {r[0] for r in db.execute(
                'SELECT sprecher FROM mehrere_personen WHERE aufnahme=? AND modell=?',
                (aufnahme, modell),
            )}

    def keine_personen(self, aufnahme, modell):
        with self.db() as db:
            return {r[0] for r in db.execute(
                "SELECT sprecher FROM mehrere_personen WHERE aufnahme=? AND modell=? AND art='keine'",
                (aufnahme, modell),
            )}

    def naechster_unbekannt(self):
        """Platzhalter für eine erkennbare Person ohne bekannten Namen: "Unbekannt N"."""
        belegt = {int(m.group(1)) for n in self.namen() if (m := re.fullmatch(r'Unbekannt (\d+)', n))}
        return f'Unbekannt {next(i for i in range(1, len(belegt) + 2) if i not in belegt)}'

    def umbenennen(self, alt, neu, zusammenfuehren=False):
        """Eine Person in allen Aufnahmen umbenennen (z.B. wenn der Name wieder einfällt).

        Gibt es den Zielnamen schon als andere Person, wird nur mit zusammenfuehren=True
        zusammengeführt; sonst Konflikt (HTTP 409), damit nichts versehentlich verschmilzt.
        """
        alt = alt.strip() if isinstance(alt, str) else ''
        neu = neu.strip() if isinstance(neu, str) else ''
        if not alt or not 1 <= len(neu) <= 120:
            raise ValueError('Bitte einen Namen mit 1–120 Zeichen eingeben.')
        if neu == alt:
            raise ValueError('Der neue Name ist identisch mit dem bisherigen.')
        vorhanden = self.namen()
        if alt not in vorhanden:
            raise ValueError(f'„{alt}“ ist keiner Aufnahme zugeordnet.')
        # Reine Groß-/Kleinschreibungs-Korrektur derselben Person ist keine Kollision.
        ziel = next((n for n in vorhanden if n != alt and n.casefold() == neu.casefold()), None)
        if ziel is not None:
            if not zusammenfuehren:
                raise Konflikt(f'„{ziel}“ gibt es schon. Beim Zusammenführen werden alle Stimmen von „{alt}“ „{ziel}“ zugeordnet.')
            neu = ziel
        seeds = self._seed_namen()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            anzahl = 0
            for tabelle in ('beispiele', 'manuelle_namen'):
                anzahl += db.execute(f'UPDATE {tabelle} SET name=? WHERE name=?', (neu, alt)).rowcount
            db.execute('UPDATE erkennung_log SET name=? WHERE name=?', (neu, alt))
            db.execute('UPDATE erkennung_log SET top1_name=? WHERE top1_name=?', (neu, alt))
            # Referenzstimmen behalten ihren Dateinamen; der Alias zeigt auf den neuen Namen.
            db.execute('UPDATE umbenennungen SET neu=? WHERE neu=?', (neu, alt))
            if alt in seeds:
                db.execute('INSERT OR REPLACE INTO umbenennungen VALUES (?,?)', (alt, neu))
            db.execute('DELETE FROM umbenennungen WHERE alt=neu')
        self._invalidate()
        return anzahl

    def _umbenennungen(self):
        with self.db() as db:
            return dict(db.execute('SELECT alt, neu FROM umbenennungen').fetchall())

    def _seed_namen(self):
        try:
            seeds = json.loads(self.referenzen.read_text()) if self.referenzen.exists() else {}
        except (OSError, ValueError):
            seeds = {}
        return set(seeds) if isinstance(seeds, dict) else set()

    def alle_markierungen(self):
        """{(aufnahme, modell): {sprecher: 'mehrere'|'keine'}}"""
        out = {}
        with self.db() as db:
            for r in db.execute('SELECT aufnahme, modell, sprecher, art FROM mehrere_personen'):
                out.setdefault((r['aufnahme'], r['modell']), {})[r['sprecher']] = r['art']
        return out

    def alle_mehrere_personen(self):
        out = {}
        with self.db() as db:
            for r in db.execute('SELECT aufnahme, modell, sprecher FROM mehrere_personen'):
                out.setdefault((r['aufnahme'], r['modell']), set()).add(r['sprecher'])
        return out

    def reviews(self, aufnahme, modell):
        with self.db() as db:
            namen = {r['sprecher']: r['name'] for r in db.execute(
                'SELECT sprecher,name FROM beispiele WHERE aufnahme=? AND modell=?', (aufnahme, modell))}
            namen.update({r['sprecher']: r['name'] for r in db.execute(
                'SELECT sprecher,name FROM manuelle_namen WHERE aufnahme=? AND modell=?', (aufnahme,modell))})
            return namen

    def alle_reviews(self):
        out = {}
        with self.db() as db:
            for r in db.execute('SELECT aufnahme, modell, sprecher, name FROM beispiele'):
                out.setdefault((r['aufnahme'], r['modell']), {})[r['sprecher']] = r['name']
            for r in db.execute('SELECT aufnahme, modell, sprecher, name FROM manuelle_namen'):
                out.setdefault((r['aufnahme'], r['modell']), {})[r['sprecher']] = r['name']
        return out

    def alle_aufteilungen(self):
        out = {}
        with self.db() as db:
            for r in db.execute('SELECT * FROM aufteilungen ORDER BY id'):
                out.setdefault((r['aufnahme'], r['transkript'], r['modell']), []).append(dict(r))
        return out

    def alle_textkorrekturen(self):
        out = {}
        with self.db() as db:
            for r in db.execute('SELECT aufnahme, transkript, segment, original, text FROM textkorrekturen'):
                out.setdefault((r['aufnahme'], r['transkript']), {})[r['segment']] = {
                    'segment': r['segment'], 'original': r['original'], 'text': r['text']
                }
        return out

    def namen(self):
        alias = self._umbenennungen()
        seeds = {alias.get(n, n) for n in self._seed_namen()}
        with self.db() as db:
            namen = {r[0] for r in db.execute('SELECT name FROM beispiele UNION SELECT name FROM manuelle_namen')}
        return sorted(namen | seeds, key=str.casefold)

    def vorschlaege(self, vektor, modell, ausschluss=None, limit=3):
        v = normalisiert(vektor)
        kandidaten = self._modell_vektoren(modell)
        return self._score_kandidaten(v, kandidaten, ausschluss=ausschluss, limit=limit)

    def vorschlag(self, vektor, modell, ausschluss=None):
        kandidaten = self.vorschlaege(vektor, modell, ausschluss)
        return kandidaten[0] if kandidaten else None

    def erkennung_statistik(self, fenster=10):
        """Chronologische Walk-Forward-Auswertung der Stimmenerkennung plus Live-Protokoll."""
        sig = self._cache_sig()
        with self._cache_lock:
            if self._stats_cache and self._stats_cache[0] == (sig, fenster):
                return self._stats_cache[1]
        with self.db() as db:
            rows = db.execute(
                'SELECT rowid, aufnahme, sprecher, modell, name, vektor, aktualisiert '
                'FROM beispiele ORDER BY aktualisiert ASC, rowid ASC'
            ).fetchall()
            live_rows = db.execute(
                'SELECT * FROM erkennung_log ORDER BY id ASC'
            ).fetchall()

        # Walk-forward Replay pro Modell, chronologisch nach Lernreihenfolge.
        by_model = {}
        for r in rows:
            try:
                vec = normalisiert(json.loads(r['vektor']))
            except (ValueError, TypeError):
                continue
            by_model.setdefault(r['modell'], []).append({
                'aufnahme': r['aufnahme'],
                'sprecher': r['sprecher'],
                'name': r['name'].strip(),
                'vektor': vec,
                'aktualisiert': r['aktualisiert'],
            })

        punkte = []
        personen_stats = {}
        gesamt_beispiele = 0
        for modell, items in by_model.items():
            kandidaten = self._seed_vektoren(modell)
            gelernt = sum(len(v) for v in kandidaten.values())
            for item in items:
                gesamt_beispiele += 1
                name = item['name']
                ziel_cf = name.casefold()
                pstats = personen_stats.setdefault(name, {
                    'name': name, 'beispiele': 0, 'geprueft': 0,
                    'treffer_top1': 0, 'treffer_eindeutig': 0, 'fehlalarme': 0,
                    'scores': [], 'verwechslungen': {},
                })
                pstats['beispiele'] += 1
                war_bekannt = any(k.strip().casefold() == ziel_cf for k in kandidaten)
                if war_bekannt:
                    vorhersagen = self._score_kandidaten(item['vektor'], kandidaten, limit=3)
                    top1 = vorhersagen[0] if vorhersagen else None
                    top2 = vorhersagen[1] if len(vorhersagen) > 1 else None
                    top1_name = top1['name'] if top1 else None
                    top1_score = top1['aehnlichkeit'] if top1 else 0.0
                    top2_score = top2['aehnlichkeit'] if top2 else 0.0
                    abstand = round(top1_score - top2_score, 4) if top2 else round(top1_score, 4)
                    eindeutig = bool(top1 and top1['eindeutig'])
                    treffer_top1 = bool(top1_name and top1_name.strip().casefold() == ziel_cf)
                    treffer_top3 = any(p['name'].strip().casefold() == ziel_cf for p in vorhersagen)
                    treffer_eindeutig = eindeutig and treffer_top1
                    fehlalarm = eindeutig and not treffer_top1
                    pstats['geprueft'] += 1
                    pstats['treffer_top1'] += int(treffer_top1)
                    pstats['treffer_eindeutig'] += int(treffer_eindeutig)
                    pstats['fehlalarme'] += int(fehlalarm)
                    if treffer_top1:
                        pstats['scores'].append(top1_score)
                    elif top1_name:
                        pstats['verwechslungen'][top1_name] = pstats['verwechslungen'].get(top1_name, 0) + 1
                    punkte.append({
                        'schritt': len(punkte) + 1,
                        'beispiele': gelernt,
                        'datum': item['aktualisiert'],
                        'aufnahme': item['aufnahme'],
                        'modell': modell,
                        'name': name,
                        'top1_name': top1_name,
                        'top1_score': top1_score,
                        'abstand': abstand,
                        'eindeutig': eindeutig,
                        'treffer_top1': treffer_top1,
                        'treffer_top3': treffer_top3,
                        'treffer_eindeutig': treffer_eindeutig,
                        'fehlalarm': fehlalarm,
                    })
                kandidaten.setdefault(name, []).append(((item['aufnahme'], item['sprecher']), item['vektor']))
                gelernt += 1

        # Rollende Metriken über Fenster berechnen
        kum_t1 = 0
        kum_eind = 0
        kum_fa = 0
        eff_fenster = max(3, min(int(fenster or 10), max(3, len(punkte) // 2 or 3))) if punkte else 10
        for idx, pt in enumerate(punkte):
            kum_t1 += int(pt['treffer_top1'])
            kum_eind += int(pt['treffer_eindeutig'])
            kum_fa += int(pt['fehlalarm'])
            start = max(0, idx - eff_fenster + 1)
            slice_pts = punkte[start:idx + 1]
            n = len(slice_pts)
            pt['rolling_top1'] = round(100.0 * sum(1 for x in slice_pts if x['treffer_top1']) / n, 1)
            pt['rolling_eindeutig'] = round(100.0 * sum(1 for x in slice_pts if x['treffer_eindeutig']) / n, 1)
            pt['rolling_aehnlichkeit'] = round(100.0 * sum(x['top1_score'] for x in slice_pts) / n, 1)
            pt['kumulativ_top1'] = round(100.0 * kum_t1 / (idx + 1), 1)
            pt['kumulativ_eindeutig'] = round(100.0 * kum_eind / (idx + 1), 1)

        geprueft = len(punkte)
        top1_quote = round(100.0 * kum_t1 / geprueft, 1) if geprueft else None
        eindeutig_quote = round(100.0 * kum_eind / geprueft, 1) if geprueft else None
        fehlalarm_quote = round(100.0 * kum_fa / geprueft, 1) if geprueft else None
        mittlere_aehnlichkeit = round(100.0 * sum(p['top1_score'] for p in punkte) / geprueft, 1) if geprueft else None
        mittlerer_abstand = round(100.0 * sum(p['abstand'] for p in punkte) / geprueft, 1) if geprueft else None

        # Trend & Diagnose: erste Hälfte vs. zweite Hälfte (oder erste vs. letzte Fensterbreite)
        if geprueft < 4:
            bewertung = {
                'status': 'wenig_daten',
                'titel': 'Noch zu wenige Vergleichspunkte',
                'text': (
                    'Sobald mindestens 4 Stimmen von bereits bekannten Personen bestätigt wurden, '
                    'zeigt der Verlauf, ob die automatische Erkennung mit der Zeit besser wird.'
                ),
                'start_top1': None,
                'ende_top1': top1_quote,
                'trend_punkte': None,
            }
        else:
            split = max(2, min(eff_fenster, geprueft // 2))
            erste = punkte[:split]
            letzte = punkte[-split:]
            start_top1 = round(100.0 * sum(1 for x in erste if x['treffer_top1']) / len(erste), 1)
            ende_top1 = round(100.0 * sum(1 for x in letzte if x['treffer_top1']) / len(letzte), 1)
            trend = round(ende_top1 - start_top1, 1)
            if fehlalarm_quote and fehlalarm_quote >= 15.0:
                bewertung = {
                    'status': 'achtung',
                    'titel': 'Viele falsche Auto-Treffer',
                    'text': (
                        f'Zuletzt {ende_top1} % Top-1-Treffer, aber {fehlalarm_quote} % eindeutige Fehlzuordnungen. '
                        'Prüfe gemischte Sprechercluster („Mehrere Personen“) oder erhöhe die Schwelle (derzeit 0,75 / Abstand 0,08).'
                    ),
                    'start_top1': start_top1,
                    'ende_top1': ende_top1,
                    'trend_punkte': trend,
                }
            elif trend >= 5.0:
                bewertung = {
                    'status': 'besser',
                    'titel': 'Erkennung wird spürbar besser',
                    'text': (
                        f'Die Top-1-Trefferquote bei bekannten Personen stieg von {start_top1} % auf zuletzt {ende_top1} % '
                        f'(+{trend} Prozentpunkte). Die neuen Stimmbeispiele helfen.'
                    ),
                    'start_top1': start_top1,
                    'ende_top1': ende_top1,
                    'trend_punkte': trend,
                }
            elif ende_top1 >= 80.0:
                bewertung = {
                    'status': 'stabil',
                    'titel': 'Stabil auf hohem Niveau',
                    'text': (
                        f'Die Top-1-Trefferquote liegt stabil bei {ende_top1} % (Start: {start_top1} %, '
                        f'automatisch eindeutig: {eindeutig_quote} %).'
                    ),
                    'start_top1': start_top1,
                    'ende_top1': ende_top1,
                    'trend_punkte': trend,
                }
            else:
                bewertung = {
                    'status': 'stagniert',
                    'titel': 'Kein klarer Fortschritt sichtbar',
                    'text': (
                        f'Die Top-1-Trefferquote liegt bei {ende_top1} % (Start: {start_top1} %, '
                        f'Änderung: {trend:+.1f} Punkte). Möglicherweise enthalten Cluster mehrere Stimmen, '
                        'die Audioqualität schwankt stark oder das Embedding-Modell/Schwellenwert sollte angepasst werden.'
                    ),
                    'start_top1': start_top1,
                    'ende_top1': ende_top1,
                    'trend_punkte': trend,
                }

        personen_liste = []
        for p in sorted(personen_stats.values(), key=lambda x: (-x['beispiele'], x['name'].casefold())):
            verwechselt = sorted(p['verwechslungen'].items(), key=lambda kv: -kv[1])
            personen_liste.append({
                'name': p['name'],
                'beispiele': p['beispiele'],
                'geprueft': p['geprueft'],
                'top1_quote': round(100.0 * p['treffer_top1'] / p['geprueft'], 1) if p['geprueft'] else None,
                'eindeutig_quote': round(100.0 * p['treffer_eindeutig'] / p['geprueft'], 1) if p['geprueft'] else None,
                'fehlalarme': p['fehlalarme'],
                'mittlere_aehnlichkeit': round(100.0 * sum(p['scores']) / len(p['scores']), 1) if p['scores'] else None,
                'haeufigste_verwechslung': verwechselt[0][0] if verwechselt else None,
            })

        live_bekannt = [r for r in live_rows if r['person_war_bekannt']]
        live_summary = {
            'gesamt': len(live_rows),
            'bekannt_geprueft': len(live_bekannt),
            'top1_quote': round(100.0 * sum(r['treffer_top1'] for r in live_bekannt) / len(live_bekannt), 1) if live_bekannt else None,
            'eindeutig_quote': round(100.0 * sum(r['treffer_eindeutig'] for r in live_bekannt) / len(live_bekannt), 1) if live_bekannt else None,
        }

        ergebnis = {
            'gesamt_beispiele': gesamt_beispiele,
            'personen_gesamt': len(personen_stats),
            'geprueft': geprueft,
            'fenster': eff_fenster,
            'top1_quote': top1_quote,
            'eindeutig_quote': eindeutig_quote,
            'fehlalarm_quote': fehlalarm_quote,
            'mittlere_aehnlichkeit': mittlere_aehnlichkeit,
            'mittlerer_abstand': mittlerer_abstand,
            'bewertung': bewertung,
            'verlauf': punkte,
            'personen': personen_liste,
            'live': live_summary,
            'schwellen': {'aehnlichkeit': 0.75, 'abstand': 0.08},
        }
        with self._cache_lock:
            self._stats_cache = ((sig, fenster), ergebnis)
        return ergebnis

    def textkorrekturen(self, aufnahme, transkript):
        with self.db() as db:
            return {r['segment']: dict(r) for r in db.execute(
                'SELECT segment, original, text FROM textkorrekturen WHERE aufnahme=? AND transkript=?',
                (aufnahme, transkript))}

    def text_speichern(self, aufnahme, transkript, segment, original, text):
        if not isinstance(text, str) or len(text) > 20000:
            raise ValueError('Text darf höchstens 20.000 Zeichen enthalten.')
        with self.db() as db:
            if text == original:
                db.execute('DELETE FROM textkorrekturen WHERE aufnahme=? AND transkript=? AND segment=?',
                           (aufnahme, transkript, segment))
            else:
                db.execute('''INSERT INTO textkorrekturen VALUES (?,?,?,?,?)
                    ON CONFLICT(aufnahme,transkript,segment) DO UPDATE SET
                    original=excluded.original, text=excluded.text''',
                    (aufnahme, transkript, segment, original, text))
        self._invalidate()

    def texte_speichern(self, aufnahme, transkript, texte, erwartet):
        if any(not isinstance(text, str) or len(text) > 100000 for _, _, text in texte):
            raise ValueError('Text ist zu lang.')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for segment, original, text in texte:
                alt = db.execute('SELECT original,text FROM textkorrekturen WHERE aufnahme=? AND transkript=? AND segment=?',
                                 (aufnahme, transkript, segment)).fetchone()
                aktuell = alt['text'] if alt and alt['original'] == original else original
                if aktuell != erwartet.get(segment):
                    raise Konflikt('Text wurde inzwischen geändert. Bitte die Aufnahme neu öffnen.')
                if text == original:
                    db.execute('DELETE FROM textkorrekturen WHERE aufnahme=? AND transkript=? AND segment=?',
                               (aufnahme, transkript, segment))
                else:
                    db.execute('INSERT OR REPLACE INTO textkorrekturen VALUES (?,?,?,?,?)',
                               (aufnahme, transkript, segment, original, text))
        self._invalidate()

    def manuell_benennen(self, aufnahme, sprecher, modell, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError('Bitte einen Namen mit 1–120 Zeichen eingeben.')
        with self.db() as db:
            db.execute('DELETE FROM mehrere_personen WHERE aufnahme=? AND sprecher=? AND modell=?',
                       (aufnahme, sprecher, modell))
            db.execute('INSERT OR REPLACE INTO manuelle_namen VALUES (?,?,?,?)',
                       (aufnahme,sprecher,modell,name.strip()))
        self._invalidate()

    def aufteilungen(self, aufnahme, transkript, modell):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM aufteilungen WHERE aufnahme=? AND transkript=? AND modell=? ORDER BY id',
                    (aufnahme,transkript,modell))]

    def lernsperren(self, aufnahme, modell):
        with self.db() as db:
            return {r[0] for r in db.execute('SELECT sprecher FROM lernsperren WHERE aufnahme=? AND modell=?',(aufnahme,modell))}

    def aufteilen(self, aufnahme, transkript, modell, basis, version, quelle=None,
                  ziel=None, start=None, ende=None, name=None, zurueck=False, quellen=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            aktuell = [r[0] for r in db.execute('SELECT id FROM aufteilungen WHERE aufnahme=? AND transkript=? AND modell=? ORDER BY id',
                                               (aufnahme,transkript,modell))]
            if version != aktuell:
                raise ValueError('Die Aufteilung wurde inzwischen geändert. Bitte die Aufnahme neu öffnen.')
            if zurueck:
                letzte = db.execute('SELECT id FROM aufteilungen WHERE aufnahme=? AND transkript=? AND modell=? AND basis=? ORDER BY id DESC LIMIT 1',
                                    (aufnahme,transkript,modell,basis)).fetchone()
                if not letzte:
                    raise ValueError('Keine Aufteilung zum Zurücknehmen vorhanden.')
                db.execute('DELETE FROM aufteilungen WHERE id=?',(letzte[0],))
                self._invalidate()
                return
            if name is not None and (not isinstance(name,str) or not 1 <= len(name.strip()) <= 120):
                raise ValueError('Bitte einen Namen mit 1–120 Zeichen eingeben.')
            db.execute('INSERT INTO aufteilungen (aufnahme,transkript,modell,basis,quelle,ziel,start,ende) VALUES (?,?,?,?,?,?,?,?)',
                       (aufnahme,transkript,modell,basis,quelle,ziel,start,ende))
            for speaker in ({quelle, ziel} if quellen is None else set(quellen) | {ziel}):
                # Gemischte Stimmabdrücke nicht weiter als Lernreferenz verwenden.
                db.execute('INSERT OR IGNORE INTO manuelle_namen SELECT aufnahme,sprecher,modell,name FROM beispiele WHERE aufnahme=? AND sprecher=? AND modell=?',
                           (aufnahme,speaker,modell))
                db.execute('DELETE FROM beispiele WHERE aufnahme=? AND sprecher=? AND modell=?',(aufnahme,speaker,modell))
                db.execute('INSERT OR IGNORE INTO lernsperren VALUES (?,?,?)',(aufnahme,speaker,modell))
            if name is not None:
                db.execute('INSERT OR REPLACE INTO manuelle_namen VALUES (?,?,?,?)',(aufnahme,ziel,modell,name.strip()))
        self._invalidate()
