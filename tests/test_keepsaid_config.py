import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from keepsaid_config import env, load_env


class KeepsaidConfigTests(unittest.TestCase):
    def test_new_name_takes_priority_over_legacy_name(self):
        with patch.dict(os.environ, {'KEEPSAID_SHARE_URL': 'new', 'SOUNDCORE_SHARE_URL': 'old'}, clear=True):
            self.assertEqual(env('SHARE_URL', 'default'), 'new')

    def test_existing_installations_keep_legacy_configuration(self):
        with patch.dict(os.environ, {'SOUNDCORE_SHARE_URL': 'old'}, clear=True):
            self.assertEqual(env('SHARE_URL', 'default'), 'old')

    def test_missing_configuration_uses_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(env('SHARE_URL', 'default'), 'default')

    def test_env_datei_mit_leerem_schluessel_und_quotes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            pfad = Path(tmp) / '.env'
            pfad.write_text(' =wert\nLABEL="\'draft\'"\nEINZELN=\'x"\nLEER=""\nNORMAL= abc \n', encoding='utf-8')
            fehler = io.StringIO()
            with redirect_stderr(fehler):
                load_env(pfad)
            self.assertIn(f'{pfad}:1:', fehler.getvalue())
            self.assertNotIn('', os.environ)
            self.assertEqual(os.environ['LABEL'], "'draft'")
            self.assertEqual(os.environ['EINZELN'], '\'x"')
            self.assertEqual(os.environ['LEER'], '')
            self.assertEqual(os.environ['NORMAL'], 'abc')
