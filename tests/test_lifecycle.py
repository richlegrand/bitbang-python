"""Session lifecycle: peers reaped on the way out, request bridges that stop
when the channel does, one SYN per stream, and refusals the connector hears
about. Driven against stubs, no WebRTC and no signaling server.
"""

import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import bitbang.adapter as adapter  # noqa: E402
from bitbang.adapter import FLAG_FIN, FLAG_SYN  # noqa: E402


def run(coro):
    """Drive a coroutine on a private loop in a private thread (see
    test_ws_reassembly_bounds.run for why not the main thread)."""
    box = {}

    def target():
        loop = asyncio.new_event_loop()
        try:
            box['value'] = loop.run_until_complete(coro)
        except BaseException as exc:
            box['error'] = exc
        finally:
            loop.close()

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


class FakeChannel:
    def __init__(self):
        self.readyState = "open"
        self.bufferedAmount = 0
        self.sent = []

    def send(self, data):
        assert self.readyState == "open", "send on a closed channel"
        self.sent.append(data)

    def flags(self, stream_id):
        return [struct.unpack('<IHH', f[:8])[1] for f in self.sent
                if struct.unpack('<I', f[:4])[0] == stream_id]


class FakePC:
    def __init__(self):
        self.connectionState = 'connected'
        self.closed = False
        self.remote = None

    async def close(self):
        self.closed = True
        self.connectionState = 'closed'

    async def setRemoteDescription(self, desc):
        self.remote = desc


class FakeWS:
    def __init__(self):
        self.closed = False
        self.sent = []

    async def close(self):
        self.closed = True

    async def send(self, data):
        self.sent.append(data)


def make(cls, app=None):
    a = object.__new__(cls)
    a.app = app
    a.debug = False
    a.server = 'test'
    a.pin = None
    a._pin_callback = None
    a.peers = {}
    a._bg_tasks = set()
    return a


def add_peer(a, client_id='c1', **extra):
    peer = {
        'pc': FakePC(), 'channel': FakeChannel(), 'pending_requests': {},
        'authenticated': True, 'auth_fails': 0, 'auth_busy': False,
        'relay_gate_task': None, 'tasks': set(), 'ws_tasks': {},
        'ws_conns': {}, 'disconnects': set(), 'ws_rx': {},
    }
    peer.update(extra)
    a.peers[client_id] = peer
    return peer


# -- _drop_peer ---------------------------------------------------------------

def test_drop_peer_releases_everything():
    a = make(adapter.BitBangBase)
    tmp = tempfile.NamedTemporaryFile(delete=False)
    tmp.write(b'half an upload')

    async def drive():
        sleeper = asyncio.ensure_future(asyncio.sleep(60))
        reader = asyncio.ensure_future(asyncio.sleep(60))
        event = asyncio.Event()
        ws = FakeWS()
        peer = add_peer(a, relay_gate_task=sleeper, ws_tasks={1: reader},
                        ws_conns={1: ws}, disconnects={event},
                        pending_requests={3: {'temp_file': tmp, 'temp_path': tmp.name}})
        await a._drop_peer('c1')
        await asyncio.sleep(0)
        return peer, sleeper, reader, event, ws

    peer, sleeper, reader, event, ws = run(drive())
    assert 'c1' not in a.peers
    assert sleeper.cancelled() and reader.cancelled()
    assert event.is_set()
    assert ws.closed
    assert peer['pc'].closed
    assert tmp.closed and not os.path.exists(tmp.name)


def test_drop_peer_ignores_a_stale_connection():
    a = make(adapter.BitBangBase)
    peer = add_peer(a)
    run(a._drop_peer('c1', FakePC()))
    assert a.peers['c1'] is peer and not peer['pc'].closed


# -- PIN ----------------------------------------------------------------------

def test_pipelined_auth_is_serialized(monkeypatch):
    """A wrong PIN waits without blocking the loop, and guesses sent while
    one is being checked are dropped rather than checked in parallel."""
    monkeypatch.setattr(adapter, 'PIN_FAIL_DELAY', 0.2)
    a = make(adapter.BitBangBase)
    a.pin = '1234'
    peer = add_peer(a, authenticated=False)
    ch = peer['channel']
    auth = json.dumps({'type': 'auth', 'pin': '0000'}).encode()

    async def drive():
        start = time.monotonic()
        await asyncio.gather(*(a._handle_control_message(ch, auth, 'c1') for _ in range(5)))
        return time.monotonic() - start

    elapsed = run(drive())
    assert peer['auth_fails'] == 1
    assert len(ch.sent) == 1
    assert elapsed < 1.0


# -- WSGI bridge --------------------------------------------------------------

def test_wsgi_stream_stops_when_channel_closes():
    """An endless SSE-style app: once the channel closes the thread stops and
    the app's iterable is closed, rather than parking forever."""
    closed = threading.Event()

    class Endless:
        def __iter__(self):
            while True:
                time.sleep(0.01)
                yield b'data: tick\n\n'

        def close(self):
            closed.set()

    def app(environ, start_response):
        start_response('200 OK', [('Content-Type', 'text/event-stream')])
        return Endless()

    a = make(adapter.BitBangWSGI, app)
    ch = FakeChannel()

    async def drive():
        task = asyncio.ensure_future(a._handle_swsp_request(ch, 1, {'pathname': '/'}))
        await asyncio.sleep(0.2)
        ch.readyState = "closed"
        await asyncio.wait_for(task, 2)

    run(drive())
    assert closed.wait(2), "WSGI iterable was never closed"
    assert ch.flags(1).count(FLAG_SYN) == 1


def test_wsgi_error_after_headers_sends_only_fin():
    def app(environ, start_response):
        start_response('200 OK', [])
        yield b'partial'
        raise RuntimeError('boom')

    a = make(adapter.BitBangWSGI, app)
    ch = FakeChannel()
    run(a._handle_swsp_request(ch, 1, {'pathname': '/'}))
    flags = ch.flags(1)
    assert flags.count(FLAG_SYN) == 1
    assert flags[-1] == FLAG_FIN


# -- ASGI bridge --------------------------------------------------------------

def test_asgi_upload_is_chunked_and_disconnect_follows():
    seen = []

    async def app(scope, receive, send):
        assert scope['asgi']['spec_version'] == '2.4'
        while True:
            msg = await receive()
            seen.append(msg)
            if not msg.get('more_body'):
                break
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})
        seen.append(await asyncio.wait_for(receive(), 1))

    a = make(adapter.BitBangASGI, app)
    ch = FakeChannel()
    size = adapter.BitBangASGI.ASGI_BODY_CHUNK * 2 + 10
    body = tempfile.TemporaryFile()
    body.write(b'x' * size)
    body.seek(0)
    run(a._handle_swsp_request(ch, 1, {'pathname': '/', 'method': 'POST'}, body))
    body.close()

    chunks = [m for m in seen if m['type'] == 'http.request']
    assert [len(m['body']) for m in chunks] == [a.ASGI_BODY_CHUNK, a.ASGI_BODY_CHUNK, 10]
    assert [m['more_body'] for m in chunks] == [True, True, False]
    assert seen[-1] == {'type': 'http.disconnect'}


def test_asgi_receive_waits_for_disconnect():
    """After the body, receive() suspends until the session goes away."""
    got = []

    async def app(scope, receive, send):
        await receive()
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'tick', 'more_body': True})
        got.append(await receive())

    a = make(adapter.BitBangASGI, app)
    peer = add_peer(a)
    ch = peer['channel']

    async def drive():
        task = asyncio.ensure_future(a._handle_swsp_request(ch, 1, {'pathname': '/'}, client_id='c1'))
        await asyncio.sleep(0.1)
        assert not got, "receive() returned before the session ended"
        for event in peer['disconnects']:
            event.set()
        await asyncio.wait_for(task, 2)

    run(drive())
    assert got == [{'type': 'http.disconnect'}]


def test_asgi_error_after_headers_sends_only_fin():
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'partial', 'more_body': True})
        raise RuntimeError('boom')

    a = make(adapter.BitBangASGI, app)
    ch = FakeChannel()
    run(a._handle_swsp_request(ch, 1, {'pathname': '/'}))
    flags = ch.flags(1)
    assert flags.count(FLAG_SYN) == 1
    assert flags[-1] == FLAG_FIN


# -- refusals on the signaling socket ----------------------------------------

def test_bad_code_refused_before_dtls():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    a = make(adapter.BitBangBase)
    a.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    a.code = 'RIGHTCODE00'
    peer = add_peer(a, challenge=os.urandom(adapter.CHALLENGE_LEN), browser_ip='')
    payload = json.dumps({'fp': 'AA==', 'nonce': 'AA==', 'code': 'WRONGCODE00',
                          'challenge': 'AA=='}).encode()
    ct = a.private_key.public_key().encrypt(payload, padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    ws = FakeWS()
    run(a.handle_answer(ws, {'client_id': 'c1', 'sdp': 'v=0\r\n',
                             'encrypted_request': base64.b64encode(ct).decode()}))

    assert peer['pc'].remote is None, "remote description set despite a bad code"
    assert peer['pc'].closed and 'c1' not in a.peers
    assert [json.loads(m) for m in ws.sent] == [
        {'type': 'error', 'client_id': 'c1', 'message': 'bad_code'}]


def test_device_busy_when_unauth_slots_full():
    a = make(adapter.BitBangBase)
    a._on_connection_request = lambda *_: None
    for i in range(adapter.MAX_UNAUTH_PEERS):
        add_peer(a, f'p{i}', authenticated=False)
    ws = FakeWS()
    run(a.handle_request(ws, {'client_id': 'late'}))
    assert [json.loads(m) for m in ws.sent] == [
        {'type': 'error', 'client_id': 'late', 'message': 'device_busy'}]
    assert 'late' not in a.peers


def test_server_error_code_preferred_over_message():
    assert adapter.BitBangBase._error_code({'code': 'preempted', 'message': 'x'}) == 'preempted'
    assert adapter.BitBangBase._error_code({'message': 'preempted'}) == 'preempted'


# -- reverse proxy ------------------------------------------------------------

@pytest.fixture
def redirecting_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/old':
                self.send_response(302)
                self.send_header('Location', '/new')
                self.send_header('Set-Cookie', 'k=v')
                self.send_header('Content-Length', '0')
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header('Content-Length', '3')
                self.end_headers()
                self.wfile.write(b'new')

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_wsgi_proxy_passes_redirects_through(redirecting_server):
    from bitbang.proxy import ReverseProxyWSGI
    proxy = ReverseProxyWSGI(redirecting_server)
    got = {}

    def start_response(status, headers):
        got['status'], got['headers'] = status, dict(headers)

    list(proxy({'REQUEST_METHOD': 'GET', 'PATH_INFO': '/old', 'SERVER_NAME': 'x'}, start_response))
    assert got['status'].startswith('302')
    assert got['headers']['Location'] == '/new'


def test_asgi_proxy_passes_redirects_through(redirecting_server):
    pytest.importorskip('aiohttp')
    from bitbang.proxy import ReverseProxyASGI
    proxy = ReverseProxyASGI(redirecting_server)
    sent = []

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(msg):
        sent.append(msg)

    async def drive():
        await proxy({'type': 'http', 'method': 'GET', 'path': '/old', 'headers': []}, receive, send)
        await proxy._session.close()

    run(drive())
    assert sent[0]['status'] == 302
