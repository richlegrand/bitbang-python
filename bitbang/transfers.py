"""Transfer reporting: sizes and progress bars on stdout.

The adapter is quiet about transfers unless given a reporter:

    adapter.transfers = ConsoleTransfers()

It then calls request() as each request arrives, upload() when a request
body starts and download() when a response starts. upload() and download()
return a tracker, or None to skip that transfer. A tracker gets
update(nbytes), a byte count, as data moves and done() at the end; an
upload tracker also gets head(chunk) with the body's first bytes. A hook
that raises is logged and otherwise ignored.
"""

import re
import sys
import time

# Smaller transfers finish too fast for a progress bar to be worth drawing.
PROGRESS_MIN_BYTES = 1024 * 1024

_MB = 1024 * 1024


def format_size(size):
    """Format a byte count for display."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != 'B' else f"{size} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def progress_line(done, total, elapsed, label=''):
    """One redrawable progress bar line, starting with a carriage return."""
    speed_mb = (done / elapsed if elapsed > 0 else 0) / _MB
    pct = done / total if total > 0 else 0
    bar_width = 30
    filled = int(bar_width * pct)
    if filled < bar_width:
        bar = '=' * filled + '>' + ' ' * (bar_width - filled - 1)
    else:
        bar = '=' * bar_width
    return (f"\r{label}[{bar}] {done / _MB:.1f}/{total / _MB:.1f} MB "
            f"({pct * 100:.0f}%) @ {speed_mb:.1f} MB/s")


def _clear_line():
    sys.stdout.write('\r' + ' ' * 80 + '\r')


def _draw(line):
    sys.stdout.write(line)
    sys.stdout.flush()


def multipart_filename(data):
    """The first filename="..." in a multipart body's opening bytes, or None."""
    header = data[:500].decode('utf-8', errors='ignore')
    match = re.search(r'filename="([^"]+)"', header)
    return match.group(1) if match else None


class _Upload:
    def __init__(self, total):
        self.total = total
        self.received = 0
        self.start = time.time()
        self.filename = None

    def head(self, chunk):
        self.filename = multipart_filename(chunk) or 'unknown'
        print(f"Upload started: {self.filename} ({format_size(self.total)})")

    def update(self, nbytes):
        self.received += nbytes
        if self.total > PROGRESS_MIN_BYTES:
            elapsed = time.time() - self.start
            _draw(progress_line(self.received, self.total, elapsed, 'Upload: '))

    def done(self):
        elapsed = time.time() - self.start
        speed = self.received / elapsed / _MB if elapsed > 0 else 0
        if self.total > PROGRESS_MIN_BYTES:
            _clear_line()
        print(f"Upload complete: {self.filename} ({format_size(self.received)}) "
              f"in {elapsed:.1f}s @ {speed:.1f} MB/s")


class _Download:
    def __init__(self, total, start):
        self.total = total
        self.sent = 0
        self.start = start
        self.last_draw = 0

    def update(self, nbytes):
        self.sent += nbytes
        now = time.time()
        if now - self.last_draw >= 0.1:
            self.last_draw = now
            _draw(progress_line(self.sent, self.total, now - self.start))

    def done(self):
        elapsed = time.time() - self.start
        speed_mb = (self.sent / elapsed if elapsed > 0 else 0) / _MB
        _clear_line()
        print(f"Sent {self.sent / _MB:.1f} MB in {elapsed:.1f}s ({speed_mb:.1f} MB/s)")


class ConsoleTransfers:
    """Reports every upload, and responses over PROGRESS_MIN_BYTES, on stdout.

    Subclass and override request() to log requests as well.
    """

    def request(self, method, pathname):
        pass

    def upload(self, total):
        return _Upload(total)

    def download(self, total, start=None):
        if total <= PROGRESS_MIN_BYTES:
            return None
        return _Download(total, time.time() if start is None else start)
