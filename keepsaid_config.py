"""Keepsaid settings with compatibility for existing installations."""
import os
import sys
from pathlib import Path


def ohne_quotes(value):
    """Genau ein passendes äußeres Anführungszeichen-Paar entfernen."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
        return value[1:-1]
    return value


def load_env(path=None):
    path=Path(path) if path else Path(__file__).resolve().parent/'.env'
    if path.exists():
        for nummer,line in enumerate(path.read_text(encoding='utf-8').splitlines(),1):
            line=line.strip()
            if line and not line.startswith('#') and '=' in line:
                key,value=line.split('=',1)
                key=key.strip()
                if not key or '\0' in line:
                    print(f'{path}:{nummer}: Ungültiger Eintrag (Variablenname fehlt) wird ignoriert.',file=sys.stderr)
                    continue
                os.environ.setdefault(key,ohne_quotes(value.strip()))


load_env()


def env(name,default=None):
    """New Keepsaid configuration wins; legacy names remain accepted."""
    return os.environ.get('KEEPSAID_'+name,os.environ.get('SOUNDCORE_'+name,default))


DEFAULT_SHARE='https://keepsaid.example.ts.net'
