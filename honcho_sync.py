"""Honcho.dev v3 Anbindung für Hermes: Aufnahmen und Transkripte gezielt synchronisieren."""
import datetime
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from titel import lade_env

DEFAULT_BASE_URL = 'https://api.honcho.dev'
DEFAULT_WORKSPACE = 'keepsaid'
BATCH_SIZE = 50


def slugify(wert, fallback='unbekannt', max_len=64):
    text = str(wert or '').strip().lower()
    for alt, neu in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        text = text.replace(alt, neu)
    text = re.sub(r'[^a-z0-9_-]+', '-', text).strip('-_')
    return (text[:max_len].strip('-_') or fallback)


def _basis_url(url):
    u = (url or DEFAULT_BASE_URL).strip().rstrip('/')
    if not u:
        u = DEFAULT_BASE_URL
    if not (u.startswith('https://') or u.startswith('http://')):
        raise ValueError('Honcho-URL muss mit https:// oder http:// beginnen.')
    if not u.endswith('/v3'):
        u += '/v3'
    return u


def _lade_lokale_honcho_config():
    """Liest optional ~/.honcho/config.json (von Hermes / Honcho CLI), falls vorhanden."""
    pfad = Path.home() / '.honcho' / 'config.json'
    if not pfad.is_file():
        return {}
    try:
        data = json.loads(pfad.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return {}
        hermes = (data.get('hosts') or {}).get('hermes') or {}
        return {
            'api_key': data.get('apiKey') or data.get('api_key') or '',
            'base_url': data.get('baseUrl') or data.get('base_url') or '',
            'workspace': hermes.get('workspace') or data.get('workspace') or '',
            'user_peer': data.get('peerName') or data.get('peer_name') or '',
        }
    except (OSError, ValueError):
        return {}


def _iso_zeit(aufgenommen, offset_sekunden=0.0):
    if not aufgenommen:
        return None
    try:
        raw = str(aufgenommen).strip()
        if raw.endswith('Z'):
            raw = raw[:-1] + '+00:00'
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        dt = dt + datetime.timedelta(seconds=max(0.0, float(offset_sekunden or 0.0)))
        return dt.astimezone(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, TypeError, OverflowError):
        return None


class HonchoSync:
    def __init__(self, pfad):
        self.pfad = Path(pfad)
        self.pfad.parent.mkdir(parents=True, exist_ok=True)
        self._job_lock = threading.Lock()
        self._batch = {
            'laeuft': False,
            'gesamt': 0,
            'fertig': 0,
            'fehler': 0,
            'aktuell': None,
            'ergebnisse': {},
        }
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('CREATE TABLE IF NOT EXISTS config (schluessel TEXT PRIMARY KEY, wert TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS sync_log (
                aufnahme TEXT PRIMARY KEY,
                session_id TEXT,
                workspace TEXT,
                inhalt_hash TEXT,
                nachrichten INTEGER DEFAULT 0,
                status TEXT DEFAULT 'offen',
                fehler TEXT DEFAULT '',
                version INTEGER DEFAULT 1,
                synchronisiert_am TEXT
            )''')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.pfad, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def _db_config(self):
        with self.db() as db:
            return {r['schluessel']: r['wert'] for r in db.execute('SELECT schluessel, wert FROM config')}

    def effektive_config(self):
        lade_env()
        lokal = _lade_lokale_honcho_config()
        gespeichert = self._db_config()
        api_key = (
            gespeichert.get('api_key')
            or os.environ.get('HONCHO_API_KEY')
            or os.environ.get('KEEPSAID_HONCHO_API_KEY')
            or lokal.get('api_key')
            or ''
        ).strip()
        base_url = (
            gespeichert.get('base_url')
            or os.environ.get('HONCHO_BASE_URL')
            or os.environ.get('KEEPSAID_HONCHO_BASE_URL')
            or lokal.get('base_url')
            or DEFAULT_BASE_URL
        ).strip()
        workspace = (
            gespeichert.get('workspace')
            or os.environ.get('HONCHO_WORKSPACE')
            or os.environ.get('KEEPSAID_HONCHO_WORKSPACE')
            or lokal.get('workspace')
            or DEFAULT_WORKSPACE
        ).strip()
        user_peer = (
            gespeichert.get('user_peer')
            or os.environ.get('HONCHO_USER_PEER')
            or lokal.get('user_peer')
            or ''
        ).strip()
        try:
            peer_map = json.loads(gespeichert.get('peer_map') or '{}')
            if not isinstance(peer_map, dict):
                peer_map = {}
        except ValueError:
            peer_map = {}
        mit_zusammenfassung = gespeichert.get('mit_zusammenfassung', '1') != '0'
        quelle = 'ui' if gespeichert.get('api_key') else (
            'env' if (os.environ.get('HONCHO_API_KEY') or os.environ.get('KEEPSAID_HONCHO_API_KEY')) else (
                'hermes' if lokal.get('api_key') else 'fehlt'
            )
        )
        return {
            'api_key': api_key,
            'base_url': base_url,
            'workspace': workspace,
            'user_peer': user_peer,
            'peer_map': peer_map,
            'mit_zusammenfassung': mit_zusammenfassung,
            'quelle': quelle,
        }

    def oeffentliche_config(self):
        cfg = self.effektive_config()
        key = cfg['api_key']
        vorschau = (key[:4] + '…' + key[-4:]) if len(key) >= 10 else ('gesetzt' if key else '')
        return {
            'konfiguriert': bool(key),
            'api_key_vorschau': vorschau,
            'quelle': cfg['quelle'],
            'base_url': cfg['base_url'],
            'workspace': cfg['workspace'],
            'user_peer': cfg['user_peer'],
            'peer_map': cfg['peer_map'],
            'mit_zusammenfassung': cfg['mit_zusammenfassung'],
        }

    def config_speichern(self, data):
        eintraege = {}
        if 'base_url' in data:
            url = str(data['base_url'] or '').strip() or DEFAULT_BASE_URL
            _basis_url(url)
            eintraege['base_url'] = url
        if 'workspace' in data:
            ws = str(data['workspace'] or '').strip()
            if not ws or len(ws) > 120:
                raise ValueError('Bitte einen gültigen Workspace-Namen eingeben.')
            eintraege['workspace'] = ws
        if 'api_key' in data and data['api_key'] is not None:
            key = str(data['api_key']).strip()
            if key == '__clear__':
                eintraege['api_key'] = ''
            elif key:
                eintraege['api_key'] = key
        if 'user_peer' in data:
            eintraege['user_peer'] = str(data['user_peer'] or '').strip()[:120]
        if 'peer_map' in data:
            pm = data['peer_map']
            if not isinstance(pm, dict):
                raise ValueError('Peer-Zuordnung muss ein Objekt sein.')
            sauber = {str(k).strip(): slugify(v, fallback='') for k, v in pm.items()
                      if str(k).strip() and slugify(v, fallback='')}
            eintraege['peer_map'] = json.dumps(sauber, ensure_ascii=False)
        if 'mit_zusammenfassung' in data:
            eintraege['mit_zusammenfassung'] = '1' if data['mit_zusammenfassung'] else '0'
        with self.db() as db:
            for k, v in eintraege.items():
                if v == '' and k == 'api_key':
                    db.execute('DELETE FROM config WHERE schluessel=?', (k,))
                else:
                    db.execute('INSERT OR REPLACE INTO config VALUES (?,?)', (k, v))
        return self.oeffentliche_config()

    @staticmethod
    def _request(method, url, api_key, payload=None, timeout=30):
        headers = {'Accept': 'application/json'}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            err_body = ''
            try:
                err_body = exc.read().decode('utf-8', errors='replace')[:300]
            except OSError:
                pass
            raise RuntimeError(f'Honcho HTTP {exc.code}: {err_body or exc.reason}') from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f'Honcho nicht erreichbar: {exc.reason}') from exc

    def verbindung_testen(self):
        cfg = self.effektive_config()
        if not cfg['api_key']:
            raise ValueError('Honcho-API-Schlüssel fehlt. Bitte in den Einstellungen oder in .env (HONCHO_API_KEY) hinterlegen.')
        base = _basis_url(cfg['base_url'])
        ws = cfg['workspace']
        _, data = self._request('POST', f'{base}/workspaces', cfg['api_key'], {'id': ws})
        return {
            'ok': True,
            'workspace': data.get('id') or ws,
            'base_url': cfg['base_url'],
        }

    def nachrichten_bauen(self, detail, zusammenfassung=None, cfg=None):
        cfg = cfg or self.effektive_config()
        peer_map_cf = {k.strip().casefold(): v for k, v in (cfg.get('peer_map') or {}).items()}
        namen_by_id = {s['id']: s.get('name') for s in detail.get('sprecher') or []}
        peers = {}
        messages = []

        def peer_fuer(display_name):
            clean = (display_name or '').strip() or 'Unbekannte Person'
            mapped = peer_map_cf.get(clean.casefold())
            pid = mapped or slugify(clean, fallback='unbekannt')
            peers.setdefault(pid, clean)
            return pid

        aufgenommen = detail.get('aufgenommen')
        titel = detail.get('titel') or detail['name']

        if cfg.get('mit_zusammenfassung') and zusammenfassung and zusammenfassung.get('text'):
            sys_peer = slugify(cfg.get('user_peer') or 'keepsaid-archiv', fallback='keepsaid-archiv')
            peers.setdefault(sys_peer, 'Keepsaid Archiv')
            header = f"[Keepsaid-Aufnahme: {titel}" + (f" · {aufgenommen}" if aufgenommen else "") + "]\n"
            header += "Zusammenfassung:\n" + zusammenfassung['text'].strip()
            msg = {'peer_id': sys_peer, 'content': header}
            ts = _iso_zeit(aufgenommen, 0.0)
            if ts:
                msg['created_at'] = ts
            messages.append(msg)

        for block in detail.get('bloecke') or []:
            text = (block.get('text') or '').strip()
            if not text:
                continue
            sp_ids = block.get('speaker_ids') or []
            namen = [namen_by_id.get(sid) for sid in sp_ids if namen_by_id.get(sid)]
            display = namen[0] if namen else (sp_ids[0] if sp_ids else 'Unbekannte Person')
            pid = peer_fuer(display)
            content = text if len(namen) <= 1 else f"[{', '.join(dict.fromkeys(namen))}] {text}"
            msg = {'peer_id': pid, 'content': content}
            ts = _iso_zeit(aufgenommen, block.get('start') or 0.0)
            if ts:
                msg['created_at'] = ts
            messages.append(msg)

        if not messages:
            raise ValueError('Aufnahme enthält keinen Text zum Synchronisieren.')

        hash_basis = json.dumps({
            'workspace': cfg['workspace'],
            'titel': titel,
            'messages': messages,
        }, ensure_ascii=False, sort_keys=True)
        inhalt_hash = hashlib.sha256(hash_basis.encode('utf-8')).hexdigest()
        return peers, messages, inhalt_hash

    def aufnahme_synchronisieren(self, detail, zusammenfassung=None, erzwingen=False):
        cfg = self.effektive_config()
        if not cfg['api_key']:
            raise ValueError('Honcho-API-Schlüssel fehlt. Bitte zuerst konfigurieren.')
        name = detail['name']
        base = _basis_url(cfg['base_url'])
        ws = cfg['workspace']
        peers, messages, inhalt_hash = self.nachrichten_bauen(detail, zusammenfassung, cfg)

        with self.db() as db:
            alt = db.execute('SELECT * FROM sync_log WHERE aufnahme=?', (name,)).fetchone()
        if (
            not erzwingen
            and alt
            and alt['status'] == 'bereit'
            and alt['workspace'] == ws
            and alt['inhalt_hash'] == inhalt_hash
        ):
            return {
                'aufnahme': name,
                'status': 'bereit',
                'uebersprungen': True,
                'session_id': alt['session_id'],
                'nachrichten': alt['nachrichten'],
                'synchronisiert_am': alt['synchronisiert_am'],
            }

        version = (alt['version'] if alt else 1)
        base_session = f"keepsaid-{slugify(name, fallback='aufnahme', max_len=96)}"
        session_id = base_session if version == 1 else f"{base_session}-v{version}"

        ws_q = urllib.parse.quote(ws, safe='')
        # 1. Workspace sicherstellen
        self._request('POST', f'{base}/workspaces', cfg['api_key'], {'id': ws})

        # 2. Bei Re-Sync vorherige Session entfernen (verhindert doppelte Nachrichten in Honcho)
        if alt and alt['session_id'] and alt['workspace'] == ws:
            old_q = urllib.parse.quote(alt['session_id'], safe='')
            try:
                self._request('DELETE', f'{base}/workspaces/{ws_q}/sessions/{old_q}', cfg['api_key'])
            except RuntimeError:
                # Falls DELETE nicht erlaubt ist, neue Session-Version verwenden.
                version += 1
                session_id = f"{base_session}-v{version}"

        # 3. Peers anlegen/abrufen
        for pid, display_name in peers.items():
            self._request(
                'POST',
                f'{base}/workspaces/{ws_q}/peers',
                cfg['api_key'],
                {'id': pid, 'metadata': {'display_name': display_name, 'source': 'keepsaid'}},
            )

        # 4. Session anlegen
        session_meta = {
            'source': 'keepsaid',
            'recording': name,
            'title': detail.get('titel') or name,
        }
        if detail.get('aufgenommen'):
            session_meta['recorded_at'] = detail['aufgenommen']
        self._request(
            'POST',
            f'{base}/workspaces/{ws_q}/sessions',
            cfg['api_key'],
            {'id': session_id, 'metadata': session_meta},
        )

        # 5. Peers der Session zuordnen (falls Endpoint unterstützt wird)
        sess_q = urllib.parse.quote(session_id, safe='')
        try:
            self._request(
                'POST',
                f'{base}/workspaces/{ws_q}/sessions/{sess_q}/peers',
                cfg['api_key'],
                {pid: {'observe_me': True, 'observe_others': True} for pid in peers},
            )
        except RuntimeError:
            pass

        # 6. Nachrichten in Batches übertragen
        for i in range(0, len(messages), BATCH_SIZE):
            chunk = messages[i:i + BATCH_SIZE]
            self._request(
                'POST',
                f'{base}/workspaces/{ws_q}/sessions/{sess_q}/messages',
                cfg['api_key'],
                {'messages': chunk},
                timeout=60,
            )

        zeitstempel = time.strftime('%Y-%m-%dT%H:%M:%S')
        with self.db() as db:
            db.execute(
                '''INSERT INTO sync_log (aufnahme, session_id, workspace, inhalt_hash, nachrichten, status, fehler, version, synchronisiert_am)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(aufnahme) DO UPDATE SET
                   session_id=excluded.session_id, workspace=excluded.workspace,
                   inhalt_hash=excluded.inhalt_hash, nachrichten=excluded.nachrichten,
                   status=excluded.status, fehler=excluded.fehler, version=excluded.version,
                   synchronisiert_am=excluded.synchronisiert_am''',
                (name, session_id, ws, inhalt_hash, len(messages), 'bereit', '', version, zeitstempel),
            )
        return {
            'aufnahme': name,
            'status': 'bereit',
            'uebersprungen': False,
            'session_id': session_id,
            'workspace': ws,
            'nachrichten': len(messages),
            'synchronisiert_am': zeitstempel,
        }

    def alle_stati(self):
        with self.db() as db:
            return {
                r['aufnahme']: {
                    'session_id': r['session_id'],
                    'workspace': r['workspace'],
                    'inhalt_hash': r['inhalt_hash'],
                    'nachrichten': r['nachrichten'],
                    'status': r['status'],
                    'fehler': r['fehler'] or '',
                    'synchronisiert_am': r['synchronisiert_am'],
                }
                for r in db.execute('SELECT * FROM sync_log')
            }

    def batch_status(self):
        with self._job_lock:
            return {**self._batch, 'ergebnisse': dict(self._batch['ergebnisse'])}

    def starte_batch(self, namen, detail_fn, summary_fn=None, erzwingen=False):
        cfg = self.effektive_config()
        if not cfg['api_key']:
            raise ValueError('Honcho-API-Schlüssel fehlt. Bitte zuerst konfigurieren.')
        eindeutig = list(dict.fromkeys(str(n) for n in namen if n))
        if not eindeutig:
            raise ValueError('Bitte mindestens eine Aufnahme auswählen.')
        with self._job_lock:
            if self._batch['laeuft']:
                raise ValueError('Eine Honcho-Synchronisierung läuft bereits.')
            self._batch = {
                'laeuft': True,
                'gesamt': len(eindeutig),
                'fertig': 0,
                'fehler': 0,
                'aktuell': eindeutig[0],
                'ergebnisse': {},
            }

        def arbeiten():
            for name in eindeutig:
                with self._job_lock:
                    self._batch['aktuell'] = name
                try:
                    detail = detail_fn(name)
                    z = summary_fn(detail) if summary_fn else None
                    res = self.aufnahme_synchronisieren(detail, z, erzwingen=erzwingen)
                    with self._job_lock:
                        self._batch['fertig'] += 1
                        self._batch['ergebnisse'][name] = res
                except Exception as exc:
                    msg = str(exc)[:400]
                    with self.db() as db:
                        db.execute(
                            '''INSERT INTO sync_log (aufnahme, status, fehler) VALUES (?,?,?)
                               ON CONFLICT(aufnahme) DO UPDATE SET status='fehler', fehler=excluded.fehler''',
                            (name, 'fehler', msg),
                        )
                    with self._job_lock:
                        self._batch['fertig'] += 1
                        self._batch['fehler'] += 1
                        self._batch['ergebnisse'][name] = {'aufnahme': name, 'status': 'fehler', 'error': msg}
            with self._job_lock:
                self._batch['laeuft'] = False
                self._batch['aktuell'] = None

        threading.Thread(target=arbeiten, daemon=True, name='honcho-sync').start()
        return self.batch_status()
