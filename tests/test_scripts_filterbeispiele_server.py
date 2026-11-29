import email.utils
import http.client
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import filterbeispiele_server as fs


class RangeServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'a.mp3').write_bytes(bytes(range(100)))
        self.mtime = (self.root / 'a.mp3').stat().st_mtime
        self.alt_root, fs.ROOT = fs.ROOT, self.root
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), fs.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        fs.ROOT = self.alt_root
        self.tmp.cleanup()

    def request(self, method='GET', path='/a.mp3', **headers):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=5)
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response, body

    def test_get_range(self):
        response, body = self.request(Range='bytes=10-19')
        self.assertEqual(response.status, 206)
        self.assertEqual(body, bytes(range(10, 20)))
        self.assertEqual(response.headers['Content-Range'], 'bytes 10-19/100')

    def test_head_ignoriert_range(self):
        response, body = self.request('HEAD', Range='bytes=10-19')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Content-Length'], '100')

    def test_unerfuellbar(self):
        response, _ = self.request(Range='bytes=200-')
        self.assertEqual(response.status, 416)

    def test_riesige_zahl_wird_ignoriert(self):
        response, body = self.request(Range='bytes=' + '9' * 5000 + '-')
        self.assertEqual(response.status, 200)
        self.assertEqual(len(body), 100)

    def test_if_range(self):
        passend = email.utils.formatdate(self.mtime, usegmt=True)
        response, body = self.request(Range='bytes=0-9', **{'If-Range': passend})
        self.assertEqual((response.status, len(body)), (206, 10))
        alt = email.utils.formatdate(self.mtime - 3600, usegmt=True)
        response, body = self.request(Range='bytes=0-9', **{'If-Range': alt})
        self.assertEqual((response.status, len(body)), (200, 100))
        response, body = self.request(Range='bytes=0-9', **{'If-Range': '"etag"'})
        self.assertEqual((response.status, len(body)), (200, 100))

    @unittest.skipIf(os.geteuid() == 0, 'root darf alles lesen')
    def test_nicht_lesbar(self):
        os.chmod(self.root / 'a.mp3', 0)
        try:
            response, _ = self.request(Range='bytes=0-9')
        finally:
            os.chmod(self.root / 'a.mp3', 0o644)
        self.assertEqual(response.status, 404)


if __name__ == '__main__':
    unittest.main()
