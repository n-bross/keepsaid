"""Lokaler Hörvergleich mit Byte-Range-Unterstützung für Audio-Seeking."""
import email.utils
import os
import re
import shutil
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'beispiele/filtervergleich'
# Vorbedingungen, die der Basis-Handler (oder niemand) auswertet: dann Range ignorieren.
VORBEDINGUNGEN = ('If-Match', 'If-None-Match', 'If-Modified-Since', 'If-Unmodified-Since')


def if_range_passt(wert, mtime):
    """Nur ein Datum, das exakt zur aktuellen Datei passt, erlaubt eine Teilantwort."""
    try:
        datum = email.utils.parsedate_to_datetime(wert)
    except (TypeError, ValueError, IndexError):
        return False  # z. B. ETag: dieser Server vergibt keine, also nicht validierbar
    return datum is not None and int(datum.timestamp()) == int(mtime)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def send_head(self):
        self.remaining = None
        header = self.headers.get('Range')
        # Range gilt nur für GET; HEAD und alles Übrige beantwortet der Basis-Handler.
        if self.command != 'GET' or not header or any(self.headers.get(h) for h in VORBEDINGUNGEN):
            return super().send_head()
        # Ziffern begrenzen: keine Riesenzahlen, die int() ablehnt oder die nichts bedeuten.
        match = re.fullmatch(r'bytes=(\d{1,18})-(\d{0,18})', header.strip())
        path = Path(self.translate_path(self.path))
        if not match or not path.is_file():
            return super().send_head()
        try:
            source = path.open('rb')
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, 'File not found')
            return None
        try:
            stat = os.fstat(source.fileno())
            if_range = self.headers.get('If-Range')
            if if_range is not None and not if_range_passt(if_range, stat.st_mtime):
                source.close()
                return super().send_head()
            size = stat.st_size
            start = int(match[1])
            end = min(int(match[2]) if match[2] else size - 1, size - 1)
            if start > end:
                source.close()
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return None
            source.seek(start)
            self.remaining = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header('Content-Type', self.guess_type(str(path)))
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.send_header('Content-Length', str(self.remaining))
            self.send_header('Last-Modified', self.date_time_string(stat.st_mtime))
            self.end_headers()
            return source
        except BaseException:
            source.close()
            raise

    def end_headers(self):
        self.send_header('Accept-Ranges', 'bytes')
        super().end_headers()

    def copyfile(self, source, output):
        if self.remaining is None:
            shutil.copyfileobj(source, output)
        else:
            while self.remaining:
                data = source.read(min(self.remaining, 65536))
                if not data:
                    break
                output.write(data)
                self.remaining -= len(data)


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', 8769), Handler).serve_forever()
