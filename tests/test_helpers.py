"""Small helpers: SWSP framing, path and header shaping, transfer reporting,
and the reverse proxies' WebSocket target."""

import json
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import bitbang.adapter as adapter  # noqa: E402
from bitbang.adapter import FLAG_DAT, FLAG_FIN, FLAG_SYN, SWSP_CHUNK_SIZE  # noqa: E402
from bitbang.proxy import ReverseProxyASGI, ReverseProxyWSGI  # noqa: E402
from bitbang.transfers import ConsoleTransfers, format_size, progress_line  # noqa: E402

from .test_lifecycle import FakeChannel, add_peer, make, run  # noqa: E402


def unpack(frame):
    sid, flags, length = struct.unpack('<IHH', frame[:8])
    return sid, flags, frame[8:8 + length]


def test_frame_header():
    assert adapter._frame(7, FLAG_SYN, b'hi') == struct.pack('<IHH', 7, FLAG_SYN, 2) + b'hi'
    assert adapter._frame(7, FLAG_FIN) == struct.pack('<IHH', 7, FLAG_FIN, 0)


def test_send_fin_with_and_without_meta():
    ch = FakeChannel()
    adapter._send_fin(ch, 3)
    adapter._send_fin(ch, 3, {'code': 1008, 'reason': 'PIN required'})
    assert unpack(ch.sent[0]) == (3, FLAG_FIN, b'')
    sid, flags, payload = unpack(ch.sent[1])
    assert (sid, flags) == (3, FLAG_FIN)
    assert json.loads(payload) == {'code': 1008, 'reason': 'PIN required'}


def test_dat_frames_split_and_report():
    class Count:
        n = 0

        def update(self, nbytes):
            self.n += nbytes

    seen = Count()
    data = b'x' * (SWSP_CHUNK_SIZE * 2 + 5)
    frames = list(adapter._dat_frames(1, data, seen))
    assert [len(unpack(f)[2]) for f in frames] == [SWSP_CHUNK_SIZE, SWSP_CHUNK_SIZE, 5]
    assert all(unpack(f)[1] == FLAG_DAT for f in frames)
    assert seen.n == len(data)
    assert list(adapter._dat_frames(1, b'')) == []


def test_split_path():
    assert adapter._split_path('/a/b?x=1&y=2') == ('/a/b', 'x=1&y=2')
    assert adapter._split_path('/a') == ('/a', '')
    assert adapter._split_path('a?q') == ('/a', 'q')


def test_fold_set_cookie():
    one = adapter._fold_set_cookie([('Content-Type', 'text/html'), ('Set-Cookie', 'a=1')])
    assert one == {'Content-Type': 'text/html', 'Set-Cookie': 'a=1'}
    two = adapter._fold_set_cookie([('set-cookie', 'a=1'), ('Set-Cookie', 'b=2')])
    assert two == {'Set-Cookie': ['a=1', 'b=2']}
    assert adapter._fold_set_cookie([]) == {}


def test_ice_urls_accepts_a_string():
    assert adapter._ice_urls({'urls': 'turn:x:3478'}) == ['turn:x:3478']
    assert adapter._ice_urls({'urls': ['stun:y']}) == ['stun:y']
    assert adapter._ice_urls({}) == []


def test_format_size():
    assert format_size(512) == '512 B'
    assert format_size(1536) == '1.5 KB'
    assert format_size(3 * 1024 * 1024) == '3.0 MB'


def test_progress_line():
    mb = 1024 * 1024
    assert progress_line(mb, 4 * mb, 1.0, 'Upload: ') == (
        '\rUpload: [=======>                      ] 1.0/4.0 MB (25%) @ 1.0 MB/s')
    assert '[' + '=' * 30 + ']' in progress_line(4 * mb, 4 * mb, 1.0)


def test_upload_tracker_names_the_file(capsys):
    up = ConsoleTransfers().upload(100)
    head = b'--b\r\nContent-Disposition: form-data; name="file"; filename="cat.jpg"\r\n'
    up.head(head)
    up.update(len(head))
    up.done()
    out = capsys.readouterr().out
    assert 'Upload started: cat.jpg (100 B)' in out
    assert 'Upload complete: cat.jpg' in out


def test_small_downloads_get_no_tracker():
    assert ConsoleTransfers().download(1024) is None
    assert ConsoleTransfers().download(2 * 1024 * 1024) is not None


def big_app(environ, start_response):
    body = b'x' * (2 * 1024 * 1024)
    start_response('200 OK', [('Content-Length', str(len(body)))])
    return [body]


def test_adapter_is_quiet_without_a_reporter(capsys):
    a = make(adapter.BitBangWSGI, big_app)
    run(a._handle_swsp_request(FakeChannel(), 1, {'pathname': '/'}))
    assert capsys.readouterr().out == ''


def test_reporter_sees_requests_and_downloads(capsys):
    class Log(ConsoleTransfers):
        def request(self, method, pathname):
            print(f"request {method} {pathname}")

    a = make(adapter.BitBangWSGI, big_app)
    a.transfers = Log()
    ch = FakeChannel()
    run(a._handle_swsp_request(ch, 1, {'pathname': '/big?x=1'}))
    out = capsys.readouterr().out
    assert 'request GET /big?x=1' in out
    assert 'Sent 2.0 MB' in out
    assert ch.flags(1)[0] == FLAG_SYN and ch.flags(1)[-1] == FLAG_FIN


def test_unknown_stream_type_is_answered_verbatim():
    a = make(adapter.BitBangBase)
    peer = add_peer(a)
    ch = peer['channel']
    syn = adapter._json_frame(1, FLAG_SYN | FLAG_FIN, {'type': 'telepathy', 'pathname': '/'})
    run(a.handle_datachannel_message(ch, syn, 'c1'))
    head, body, fin = (unpack(f) for f in ch.sent)
    assert json.loads(head[2])['status'] == 500
    assert body[2] == b'unsupported stream type: telepathy'
    assert fin[1] == FLAG_FIN


def test_proxy_ws_target():
    assert ReverseProxyWSGI('localhost:8080').ws_target == 'localhost:8080'
    assert ReverseProxyWSGI('http://h:1/app/').ws_target == 'h:1/app'
    assert ReverseProxyASGI('https://h').ws_target is None


def test_fileshare_logs_downloads(capsys):
    from bitbang.apps.fileshare.app import FileshareTransfers
    log = FileshareTransfers()
    log.request('GET', '/api/download?path=docs/a%20b.txt')
    log.request('GET', '/download')
    log.request('GET', '/api/list?path=docs')
    assert capsys.readouterr().out == (
        'Download of a b.txt requested\nDownload requested\n')


class Raising:
    """A reporter, and its trackers, that raise from every hook."""

    def __getattr__(self, name):
        def hook(*args):
            if name in ('upload', 'download'):
                return Raising()
            raise RuntimeError(f"{name} broke")
        return hook


class RaisingFactory:
    def request(self, *args):
        raise RuntimeError("request broke")

    def upload(self, *args):
        raise RuntimeError("upload broke")

    def download(self, *args):
        raise RuntimeError("download broke")


def upload_through(a, ch, body):
    async def drive():
        syn = adapter._json_frame(1, FLAG_SYN, {'type': 'http', 'method': 'POST',
                                                'pathname': '/up', 'contentLength': len(body)})
        await a.handle_datachannel_message(ch, syn, 'c1')
        for off in range(0, len(body), SWSP_CHUNK_SIZE):
            last = off + SWSP_CHUNK_SIZE >= len(body)
            flags = FLAG_DAT | (FLAG_FIN if last else 0)
            chunk = adapter._frame(1, flags, body[off:off + SWSP_CHUNK_SIZE])
            await a.handle_datachannel_message(ch, chunk, 'c1')
    run(drive())


def echo_app(environ, start_response):
    body = environ['wsgi.input'].read()
    start_response('200 OK', [('Content-Length', str(len(body)))])
    return [body]


def test_raising_hooks_never_affect_a_request(capsys):
    for reporter in (Raising(), RaisingFactory()):
        a = make(adapter.BitBangWSGI, echo_app)
        a.transfers = reporter
        peer = add_peer(a)
        ch = peer['channel']
        body = b'y' * (2 * 1024 * 1024 + 3)
        upload_through(a, ch, body)
        frames = [unpack(f) for f in ch.sent]
        assert [f[1] for f in frames].count(FLAG_SYN) == 1
        assert [f[1] for f in frames].count(FLAG_FIN) == 1
        assert json.loads(frames[0][2])['status'] == 200
        assert b''.join(f[2] for f in frames if f[1] == FLAG_DAT) == body
        assert peer['pending_requests'] == {}
        assert 'raised' in capsys.readouterr().out


def test_ws_target_false_overrides_the_apps():
    a = make(adapter.BitBangBase, ReverseProxyWSGI('127.0.0.1:9'))
    a.ws_target = False
    peer = add_peer(a)
    ch = peer['channel']
    run(a._handle_ws_open(ch, 5, {'pathname': '/ws'}, peer, 'c1'))
    assert [unpack(f) for f in ch.sent] == [(5, FLAG_FIN, b'')]
