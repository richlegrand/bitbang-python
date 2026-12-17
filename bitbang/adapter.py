"""BitBang adapters for WebRTC DataChannel.

This module provides adapters that bridge web apps to WebRTC DataChannels
via the BitBang signaling server. Subclass to add media tracks.

Classes:
    BitBangBase: Abstract base class with shared WebRTC/signaling functionality
    BitBangWSGI: Adapter for WSGI apps (Flask, Django)
    BitBangASGI: Adapter for ASGI apps (FastAPI, Starlette)

Example usage (Flask):
    from flask import Flask
    from bitbang import BitBangWSGI

    app = Flask(__name__)

    @app.route('/')
    def index():
        return 'Hello from BitBang!'

    adapter = BitBangWSGI(app)  # UID auto-generated from identity
    adapter.run()

Example usage (FastAPI):
    from fastapi import FastAPI
    from bitbang import BitBangASGI

    app = FastAPI()

    @app.get('/')
    async def index():
        return 'Hello from BitBang!'

    adapter = BitBangASGI(app)  # UID auto-generated from identity
    adapter.run()
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import ssl
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.sdp import candidate_from_sdp
import websockets

# SWSP (Simple WebRTC Streaming Protocol) constants
FLAG_SYN = 0x0001
FLAG_FIN = 0x0004
FLAG_DAT = 0x0000
FLAG_MORE = 0x0002  # non-final fragment of a chunked WS message

# Brute-force bounds, mirroring the Go proxy (internal/session/control.go and
# cmd/bitbang/serve.go). A connector must already hold the access code to open
# a data channel at all, but these cap how fast PINs can be guessed.
MAX_AUTH_FAILS = 3      # wrong PINs tolerated per session before its DC closes
MAX_UNAUTH_PEERS = 10   # concurrent pre-auth sessions allowed at once
PIN_FAIL_DELAY = 2.0    # seconds before answering a wrong PIN (Go's pinFailDelay)

# Bounds on WebSocket message reassembly. A peer sending an endless run of
# FLAG_MORE fragments and never a final chunk would otherwise grow the buffer
# until the process dies.
#
# All three are needed. A per-stream cap alone just moves the attack to opening
# more streams, so the per-session total bounds the sum, and the stream count
# bounds how many partial messages can be held at once regardless of size.
#
# Generous enough that no legitimate WebSocket message should reach them: the
# browser fragments at 32 KB, so the per-stream cap is 128 fragments of a single
# message still in flight.
MAX_WS_REASSEMBLY = 4 * 1024 * 1024        # bytes buffered for one stream
MAX_WS_REASSEMBLY_TOTAL = 16 * 1024 * 1024  # bytes buffered across one session
MAX_WS_REASSEMBLY_STREAMS = 64              # streams holding a partial message

# Direct-bias grace: how long the device (the ICE-controlling agent, which in
# aioice uses aggressive nomination) withholds the connector's relay candidate
# from aioice so a direct pair can win even on a slow device. Generous on
# purpose — TURN bandwidth is the scarce resource and a slower relay fallback
# is acceptable. Mirrors relayAcceptanceMinWait on the Go listener. See
# bitbang/CONVENTIONS.md "Favoring direct on slow & embedded devices".
RELAY_GRACE = 8.0  # seconds


# Bidirectional-verify helpers --------------------------------------------
#
# The browser RSA-OAEP encrypts {fp, nonce, code, challenge} to the device's pubkey
# and rides it on the answer. We decrypt, check the fingerprint against the
# fingerprint actually in the SDP (a rogue relay rewriting SDPs would
# mismatch), and reply with sha256(nonce) on stream 0 as soon as the data
# channel opens. The browser doesn't trust the channel until that hash lands.

_FINGERPRINT_RE = re.compile(r'^a=fingerprint:sha-256\s+([0-9A-Fa-f:]+)\s*$', re.IGNORECASE | re.MULTILINE)


def _extract_dtls_fingerprint(sdp: str) -> str:
    """Return the sha-256 DTLS fingerprint from an SDP, uppercased.

    Mirrors the same extraction in peer/verify.go and bootstrap.js so the
    three sides compare strings without normalization games.
    """
    m = _FINGERPRINT_RE.search(sdp or '')
    return m.group(1).upper() if m else ''


# The device challenge (bitbang-docs/device-origins.md, "The device
# challenge"): every offer carries CHALLENGE_LEN fresh random bytes, and the
# payload that names them is good for that connection only. The payload is
# {fp, nonce, code, challenge}, where fp is the answer's DTLS fingerprint as
# its 32 bytes in base64 -- compact, so the payload fits RSA-2048 OAEP's 190
# bytes. The older {fingerprint, nonce, code} form could be replayed by
# whoever captured it, so it is refused, as the ESP32's verify_binding.c does.
CHALLENGE_LEN = 16


class VerifyError(Exception):
    """The payload is not bound to this connection."""


def _check_binding(req: dict, sdp_fingerprint: str, issued) -> None:
    """Check a decrypted payload belongs to this connection.

    sdp_fingerprint is the answer SDP's, as _extract_dtls_fingerprint gives
    it; issued is the challenge this connection's offer carried, or None.
    Raises VerifyError if the payload isn't bound to this connection.
    """
    if not sdp_fingerprint:
        raise VerifyError("no sha-256 fingerprint in answer SDP")
    if 'fingerprint' in req:
        raise VerifyError("payload is in the older, replayable form")
    if 'fp' not in req or 'challenge' not in req:
        raise VerifyError("payload has no fp or challenge")
    if not issued or len(issued) != CHALLENGE_LEN:
        raise VerifyError("payload names a challenge, but this connection issued none")
    try:
        got = base64.b64decode(req['challenge'], validate=True)
        fp = base64.b64decode(req['fp'], validate=True)
    except Exception:
        raise VerifyError("payload's challenge or fp is not base64")
    if not hmac.compare_digest(got, issued):
        raise VerifyError("challenge is not this connection's")
    try:
        want = bytes.fromhex(sdp_fingerprint.replace(':', ''))
    except ValueError:
        raise VerifyError("answer SDP's fingerprint is not hex")
    if len(want) != 32 or not hmac.compare_digest(fp, want):
        raise VerifyError(
            f"DTLS fingerprint mismatch: browser claimed {fp.hex()}, "
            f"SDP has {sdp_fingerprint}, possible rogue relay")


SWSP_CHUNK_SIZE = 16384  # 16KB chunks

BANNER = r"""             ___                ____
 _   _ _    /   \              |   /
| |_(_) |_ /  ) /___ ___  ___ _|  /
| _ \ |  _/  ) \/ _ `/  \/ _ `/|_/
|___/_|\_/_____/\_,_/_/_/\_, /(_)
                        /___/"""


def _default_on_preempted():
    """Library-default OnPreempted callback. Logs a single line and returns.
    The reconnect-storm prevention (BitBangBase._preempted flag check in
    connect) is separate and not configurable: without it, two instances
    racing for the same UID would ping-pong forever. This callback is the
    library's polite default for letting the operator know what happened.

    CLI scripts (bitbang-fileshare, bitbang-webcam, __main__) override
    this with a print-and-exit closure; library users typically log into
    their own logger and/or trigger an application-level reset.
    """
    print("Another instance with the same UID has registered. Stopping reconnect.")


def add_bitbang_args(parser):
    """Add common BitBang CLI arguments to an argparse parser."""
    import argparse
    group = parser.add_argument_group('bitBang options')
    group.add_argument('--ephemeral', action='store_true',
                       help='Use a temporary identity (not saved to disk)')
    group.add_argument('--identity', metavar='PATH',
                       help='Use a specific identity file')
    group.add_argument('--regenerate', action='store_true',
                       help='Delete and regenerate identity')
    group.add_argument('--server', default=None,
                       help='Signaling server hostname (default: bitba.ng)')
    group.add_argument('--debug', action='store_true',
                       help='Enable verbose logging')
    group.add_argument('--turn-url', metavar='URL',
                       help='TURN server URL (e.g. turn:myserver.com:3478)')
    group.add_argument('--turn-user', metavar='USER',
                       help='TURN server username')
    group.add_argument('--turn-credential', metavar='PASS',
                       help='TURN server credential')
    group.add_argument('--pin', metavar='PIN',
                       help='PIN to protect access')
    return group


def bitbang_kwargs(args, program_name=None):
    """Convert parsed args to BitBang adapter constructor kwargs."""
    kwargs = {
        'program_name': program_name,
        'ephemeral': args.ephemeral,
        'identity_path': args.identity,
        'regenerate': args.regenerate,
        'server': args.server,
        'debug': args.debug,
        'pin': getattr(args, 'pin', None),
    }
    if args.turn_url:
        ice_server = {'urls': [args.turn_url]}
        if args.turn_user:
            ice_server['username'] = args.turn_user
        if args.turn_credential:
            ice_server['credential'] = args.turn_credential
        kwargs['ice_servers'] = [ice_server]
    return kwargs


class BitBangBase:
    """Base class for BitBang adapters.

    Handles WebRTC signaling, peer connections, and SWSP protocol.
    Subclasses implement app-specific request handling (WSGI or ASGI).

    Subclass and override setup_peer_connection() to add media tracks.
    """

    DEFAULT_SERVER = "bitba.ng"

    def __init__(self, app, server=None, debug=False,
                 ephemeral=False, identity_path=None, regenerate=False,
                 ice_servers=None, program_name=None,
                 pin=None, product=None, product_version=None,
                 install_hint=None):
        """Initialize the adapter.

        Args:
            app: Web application (WSGI or ASGI)
            server: Signaling server hostname (default: bitba.ng)
            debug: Enable verbose logging (ICE candidates, SDP, etc.)
            ephemeral: Use temporary identity (not saved to disk)
            identity_path: Path to specific identity file
            regenerate: Delete and regenerate identity
            ice_servers: Custom ICE server config (browser-native format)
            program_name: Program name for identity (e.g. 'fileshare', 'webcam')
            pin: Simple PIN string for access protection. For per-path
                 custom auth, register a checker via @adapter.pin_callback.
            product: Row to read from the server's latest-release table
                 when deciding whether to print an update notice.
                 Defaults to "python", this package. An application that
                 embeds it should name itself instead -- someone running
                 the OctoPrint plugin upgrades the plugin, not this
                 library, so telling them about this library's release
                 would send them to the wrong place.
            product_version: The version to compare against, paired with
                 `product`. Defaults to this package's own.
            install_hint: Upgrade command or URL appended to the notice.
        """
        from . import __version__

        self.product = product or "python"
        self.product_version = product_version or __version__
        self.install_hint = install_hint or (
            "pip install --upgrade bitbang" if self.product == "python" else None
        )

        from .identity import load_or_create_identity, public_key_to_base64

        self.private_key, self.uid, self.code = load_or_create_identity(
            program_name=program_name,
            ephemeral=ephemeral,
            identity_path=identity_path,
            regenerate=regenerate
        )
        self.public_key_b64 = public_key_to_base64(self.private_key.public_key())

        self.app = app
        self.program_name = program_name
        self.server = server or self.DEFAULT_SERVER
        self.debug = debug
        self.ice_servers = ice_servers  # custom TURN config (browser-native format)
        self._last_ice_servers = []   # latest ICE servers from signaling server
        self.pin = pin
        # Set via the @pin_callback decorator below.
        self._pin_callback = None
        self.ws_target = None  # Set to "host:port" to enable WebSocket bridging
        self.peers = {}  # client_id -> {'pc': RTCPeerConnection, 'channel': DataChannel}
        # Strong references to tasks nobody awaits, so the loop can't
        # garbage-collect them mid-flight.
        self._bg_tasks = set()

        # Set via the @on_connection_request decorator below. Defaults to
        # None, in which case handle_request falls back to its own print().
        self._on_connection_request = None

        # Preempt state and callback. _preempted is the storm-breaker: when
        # True, the signaling loop stops reconnecting. One-way transition,
        # never cleared. _on_preempted is the user-replaceable callback;
        # defaults to a library-supplied function that logs one line.
        # Hosts override via the @on_preempted decorator below.
        self._preempted = False
        self._on_preempted = _default_on_preempted

    def on_connection_request(self, fn):
        """Decorator: register a callback fired on each new browser connection.

        When set, the callback replaces the adapter's default
        ``print("Connection request from ...")`` output. Use it to route
        the event into a host application's structured logger:

            @adapter.on_connection_request
            def log_connection(client_id, browser_ip):
                logger.info(f"... {client_id} ... {browser_ip}")

        The callback signature is ``fn(client_id: str, browser_ip: str)``.
        Exceptions raised by the callback are caught and printed but do
        not abort the connection.
        """
        self._on_connection_request = fn
        return fn

    def on_preempted(self, fn):
        """Decorator: register a callback fired when another instance has
        registered with this UID and the signaling server has taken our
        slot. The library has already set _preempted = True and will exit
        the signaling loop by the time this fires — the host application
        decides what additional action to take (log, alert, exit, retry
        with --ephemeral, etc.).

            @adapter.on_preempted
            def handle():
                logger.warning("bitBang preempted")
                sys.exit(2)

        Signature: ``fn()``. No arguments — there's nothing useful to
        report beyond "this happened." Exceptions raised by the callback
        are caught and printed; the signaling loop exits regardless.

        Replaces the library default, which logs a single line. To
        suppress output entirely, assign ``adapter._on_preempted =
        lambda: None``.
        """
        self._on_preempted = fn
        return fn

    def pin_callback(self, fn):
        """Decorator: register a per-path PIN/auth checker.

        Takes precedence over the simple ``pin=`` constructor arg.
        Lets you decide on a per-request basis whether a PIN is required
        and (if entered) whether it's valid:

            @adapter.pin_callback
            def check(path, pin):
                if not path.startswith('/admin'):
                    return True             # no PIN needed
                return pin == '1234'        # admin paths require this PIN

        Signature: ``fn(path: str, pin: str) -> bool``. Called with
        ``pin=''`` to ask "is a PIN required for this path?" — return
        ``True`` to bypass the prompt, ``False`` to demand one. Called
        with the entered PIN to validate it.
        """
        self._pin_callback = fn
        return fn

    @property
    def url(self):
        """The public BitBang URL for this device.

        Single source of truth for the URL — consumers (plugins, wrappers,
        downstream apps) should read this rather than reconstruct it from
        ``server`` / ``uid`` / ``code``, since the exact shape (fragment
        placement, flag syntax, etc.) is the protocol's concern, not
        theirs.

        Layout: ``https://<server>/<uid>#<code>[!<flags>]``. The fragment
        carries the access code and any Bitbang flags; the signaling
        server never sees any of it (browsers don't transmit fragments).
        Grammar and flag list live in ``bitbang/CONVENTIONS.md``. When
        ``self.debug`` is set the URL includes ``!debug``, which opens
        the bootstrap UI in step-by-step mode.
        """
        url = f"https://{self.server}/{self.uid}#{self.code}"
        if self.debug:
            url += "!debug"
        return url

    def setup_peer_connection(self, pc, client_id):
        """Hook for subclasses to add media tracks.

        Called after RTCPeerConnection is created but before offer is generated.
        Override this method to add video/audio tracks.

        Args:
            pc: RTCPeerConnection instance
            client_id: Unique identifier for this client connection
        """
        pass

    def get_stream_metadata(self):
        """Return stream metadata mapping mid -> name.

        Override this to provide stream names for media tracks.
        The bootstrap page uses this to wire <video>/<audio> elements.

        Returns:
            dict: Mapping of media line index to stream name, which is
                  <presentation>/<component> so that one page binds the same
                  name whichever transport carries the frames
                  e.g., {"0": "cam/video", "1": "cam/audio"}
        """
        return {}

    def _spawn(self, coro):
        """Run a coroutine as a task, holding a reference until it finishes."""
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _resolve_turn_ips(self, ice_servers):
        """Resolve TURN server hostnames to IPs for relay detection."""
        loop = asyncio.get_running_loop()
        ips = set()
        for server in ice_servers:
            urls = server.get('urls', [])
            if isinstance(urls, str):
                urls = [urls]
            for url in urls:
                if url.startswith('turn'):
                    host = url.split(':')[1] if ':' in url else None
                    if host:
                        try:
                            infos = await loop.getaddrinfo(host, None)
                        except OSError:
                            continue
                        ips.update(info[4][0] for info in infos)
        return ips

    def get_ice_servers(self):
        """Return the latest ICE servers from the signaling server (browser-native format)."""
        return self._last_ice_servers

    def _build_rtc_config(self, ice_servers):
        """Convert browser-native iceServers list to aiortc RTCConfiguration."""
        if not ice_servers:
            return RTCConfiguration([])
        rtc_servers = []
        for server in ice_servers:
            urls = server.get('urls', [])
            username = server.get('username')
            credential = server.get('credential')
            if username and credential:
                rtc_servers.append(RTCIceServer(
                    urls=urls, username=username, credential=credential
                ))
            else:
                rtc_servers.append(RTCIceServer(urls=urls))
        return RTCConfiguration(rtc_servers)

    async def connect(self):
        """Main signaling loop - connect to server and handle messages."""
        self._loop = asyncio.get_event_loop()
        uri = f"wss://{self.server}/ws/device/{self.uid}"
        ssl_context = ssl.create_default_context()

        while True:
            try:
                print(f"Connecting to {self.server}...")
                async with websockets.connect(uri, ssl=ssl_context, ping_interval=60, ping_timeout=60) as ws:
                    if not await self._register(ws):
                        return
                    await self._message_loop(ws)

            except (OSError, websockets.exceptions.ConnectionClosed) as e:
                print(f"Connection lost: {e}, retrying in 3s...")
                await asyncio.sleep(3)
            except Exception as e:
                print(f"Unexpected error: {e}")
                await asyncio.sleep(3)

            # Storm-breaker: if the signaling server told us another
            # instance has this UID, don't reconnect — that would just
            # kick them out and trigger their reconnect, ad infinitum.
            # The OnPreempted callback has already fired inside
            # _message_loop; nothing more to do here beyond exiting.
            if self._preempted:
                return

    async def _register(self, ws):
        """Send registration and wait for the server to acknowledge. Returns True on success.

        The signaling server no longer challenges devices to prove private-key
        possession; the browser-side bidirectional verify catches imposters
        end-to-end. The server still enforces UID == hash(public_key) so a
        device can only register a UID derived from its own pubkey.
        """
        from .identity import print_qr_code

        from . import PROTOCOL_VERSION

        # Send registration with public key and protocol version
        reg = {
            'type': 'register',
            'uid': self.uid,
            'public_key': self.public_key_b64,
            'protocol': PROTOCOL_VERSION,
        }
        if self.ice_servers:
            reg['ice_servers'] = self.ice_servers
        await ws.send(json.dumps(reg))

        data = json.loads(await ws.recv())

        if data['type'] == 'registered':
            url = self.url
            print(BANNER)
            from bitbang import __version__
            print(f"bitbang-python v{__version__}")
            if self.debug:
                import aiortc
                print(f"  aiortc {aiortc.__version__}, websockets {websockets.__version__}, Python {sys.version.split()[0]}")
            print()
            print_qr_code(url)
            print(f"\nReady: {url}\n")

            # The same reply carries the latest release of every BitBang
            # client project. We send nothing to get it, and read only
            # our own row. Printed once per registration; a reconnect
            # loop re-registers, so this is the one place it belongs
            # rather than anywhere in the message loop.
            from .update import update_notice
            notice = update_notice(
                data.get('versions'),
                self.product_version,
                self.product,
                self.install_hint,
            )
            if notice:
                print(f"{notice}\n")
            return True

        if data['type'] == 'error':
            if self._error_code(data) == 'protocol_too_old':
                print("\nPlease upgrade bitbang:")
                print("  pip install --upgrade bitbang\n")
            else:
                print(f"Registration failed: {data.get('message')}")
            return False

        print(f"Unexpected message from server: {data.get('type')}")
        return False

    async def _message_loop(self, ws):
        """Dispatch incoming signaling messages."""
        while True:
            data = json.loads(await ws.recv())
            msg_type = data.get('type')

            # Intercept the typed preempted error before dispatching.
            # We don't surface it to other handlers because it's a
            # signaling-layer concern — fire the user callback (with the
            # default catching uncaught exceptions so a buggy callback
            # can't strand us in a bad state), set the storm-breaker
            # flag, and let connect() exit cleanly.
            if msg_type == 'error' and self._error_code(data) == 'preempted':
                self._preempted = True
                try:
                    self._on_preempted()
                except Exception as cb_err:
                    print(f"on_preempted callback raised: {cb_err}")
                return

            if msg_type == 'request':
                if self.debug:
                    print("Received connection request", data)
                # A task, so one peer's ICE gathering doesn't hold up every
                # other peer's answers and candidates.
                self._spawn(self.handle_request(ws, data))

            elif msg_type == 'answer':
                if self.debug:
                    print("Received answer", data)
                await self.handle_answer(ws, data)

            elif msg_type == 'candidate':
                if self.debug:
                    print("Received candidate", data)
                self._add_ice_candidate(data)

            elif msg_type == 'error':
                print(f"Signaling error: {data.get('message')}")

    @staticmethod
    def _error_code(data):
        """The token of a server error: `code`, or `message` from a server
        that predates `code` (signaling.md section 5)."""
        return data.get('code') or data.get('message')

    def _add_ice_candidate(self, data):
        """Parse a remote ICE candidate and feed it to the peer connection.

        Direct-bias gate (CONVENTIONS.md "Favoring direct on slow & embedded
        devices"): aioice is the ICE-controlling agent here and uses aggressive
        nomination — the first candidate pair to validate wins, with no relay
        grace. A relay pair validates fast and reliably, so on a slow device it
        would beat a still-punching direct pair. So we control *what aioice
        sees*: host/srflx candidates are added immediately, but a relay
        candidate is buffered and only added after RELAY_GRACE if no direct
        pair has connected by then (on_ice_state drops the buffer if it has).

        Forced-relay (!relay/--relay) short-circuit: in normal trickle the
        connector's host/srflx always arrive before its relay candidate (they
        need no TURN Allocate, and the connector even delays relay), so a relay
        candidate arriving with no direct candidate seen yet means relay-only
        gathering — admit it immediately rather than stalling for the grace.
        """
        client_id = data.get('client_id')
        peer = self.peers.get(client_id)
        if peer is None:
            if self.debug:
                print(f"Unknown client_id in candidate: {client_id}")
            return

        pc = peer['pc']
        candidate_info = data['candidate']
        cand_str = candidate_info.get('candidate') or ''
        # Firefox ends gathering with a candidate whose string is empty, and
        # browsers already installed still forward it. Nothing to add -- and
        # candidate_from_sdp asserts on it, which used to take this whole
        # signaling loop down for a few seconds after every Firefox connection.
        if not cand_str:
            return
        if cand_str.startswith('candidate:'):
            cand_str = cand_str[10:]

        candidate = candidate_from_sdp(cand_str)
        candidate.sdpMid = candidate_info['sdpMid']
        candidate.sdpMLineIndex = candidate_info['sdpMLineIndex']

        # Gate relay candidates, but only once a direct candidate has been seen
        # (otherwise it's relay-only gathering — admit immediately).
        if candidate.type == 'relay' and peer['saw_direct'] and not peer['relay_resolved']:
            peer['buffered_relay'].append(candidate)
            if peer['relay_gate_task'] is None:
                peer['relay_gate_task'] = asyncio.ensure_future(self._relay_gate(peer))
            if self.debug:
                print(f"Buffered relay candidate for {client_id} "
                      f"({len(peer['buffered_relay'])} held, {RELAY_GRACE}s grace)")
            return

        if candidate.type != 'relay':
            peer['saw_direct'] = True

        asyncio.ensure_future(pc.addIceCandidate(candidate))
        if self.debug:
            print(f"Added remote {candidate.type} candidate for {client_id}")

    async def _relay_gate(self, peer):
        """Wait out the direct-bias grace, then release any buffered relay
        candidates if the peer hasn't already connected on a direct pair."""
        try:
            await asyncio.sleep(RELAY_GRACE)
        except asyncio.CancelledError:
            return
        self._release_relay(peer, reason="grace expired")

    def _release_relay(self, peer, reason):
        """Feed buffered relay candidates to aioice (idempotent). Operates on
        the captured peer dict so a stale task can't touch a newer session."""
        if peer.get('relay_resolved'):
            return
        peer['relay_resolved'] = True
        buffered = peer['buffered_relay']
        peer['buffered_relay'] = []
        if self.debug and buffered:
            print(f"Releasing {len(buffered)} relay candidate(s) ({reason})")
        pc = peer['pc']
        for candidate in buffered:
            asyncio.ensure_future(pc.addIceCandidate(candidate))

    async def handle_request(self, ws, message):
        """Handle connection request from browser - create offer and send it."""
        try:
            client_id = message.get('client_id')

            # browser_ip is supplied by the signaling server (the browser
            # can't set it itself); '?' when the server didn't provide one
            # (older signaling server, or local testing).
            browser_ip = message.get('browser_ip') or '?'
            if self._on_connection_request is not None:
                try:
                    self._on_connection_request(client_id, browser_ip)
                except Exception as cb_err:
                    print(f"on_connection_request callback raised: {cb_err}")
            else:
                print(f"Connection request from {client_id} (browser_ip={browser_ip})")

            # Clean up previous connection for this client if any
            if client_id in self.peers:
                await self._drop_peer(client_id)
                if self.debug:
                    print(f"Cleaned up previous connection for {client_id}")

            # Cap concurrent un-authenticated sessions to blunt parallel PIN
            # brute-force (mirrors the Go listener).
            if self._count_unauth_live() >= MAX_UNAUTH_PEERS:
                print(f"Rejecting connection from {client_id}: too many pending "
                      f"sessions ({MAX_UNAUTH_PEERS})")
                await self._send_peer_error(ws, client_id, "device_busy")
                return

            # Create peer connection with ICE servers from signaling server
            ice_servers = message.get('ice_servers') or []
            self._last_ice_servers = ice_servers
            turn_ips = await self._resolve_turn_ips(ice_servers)
            if client_id in self.peers:
                # A newer request for this client took over while we resolved.
                return
            # Requests run concurrently, so check the cap again now that the
            # resolve has yielded. Nothing below awaits before the peer is
            # stored, so this check and the insert can't be interleaved.
            if self._count_unauth_live() >= MAX_UNAUTH_PEERS:
                print(f"Rejecting connection from {client_id}: too many pending "
                      f"sessions ({MAX_UNAUTH_PEERS})")
                await self._send_peer_error(ws, client_id, "device_busy")
                return
            pc = RTCPeerConnection(self._build_rtc_config(ice_servers))

            # Allow subclasses to add media tracks
            self.setup_peer_connection(pc, client_id)

            # Create DataChannel (we are the offerer, so we create it)
            channel = pc.createDataChannel("http")
            if self.debug:
                print(f"Created datachannel: {channel.label} for {client_id}")

            # Store peer info
            self.peers[client_id] = {
                'pc': pc,
                'channel': channel,
                'pending_requests': {},  # stream_id -> {'meta': {...}, ...}
                # browser_ip is supplied by the signaling server (the
                # browser can't set it itself); used to attribute bad-code
                # attempts to a source IP in the log.
                'browser_ip': message.get('browser_ip', ''),
                # Bidirectional-verify state, set by handle_answer once the
                # encrypted payload riding on the SDP checks out. A payload
                # that doesn't drops the peer before DTLS starts.
                'verify_nonce': None,
                # This connection's challenge, sent in its offer. Taken out
                # by handle_answer, so no second answer can name it.
                'challenge': os.urandom(CHALLENGE_LEN),
                # SECURITY: SWSP authentication gate. Flipped True only
                # after a successful stream-0 connect (no PIN required)
                # or stream-0 auth (correct PIN). Until then, no non-zero
                # stream may be dispatched to a handler — otherwise an
                # attacker who has the DTLS channel up can skip the
                # control handshake and reach the application directly.
                # Reported by jacopotediosi against OctoPrint-BitBang
                # 0.2.7 (plugins.octoprint.org PR #1443).
                'authenticated': False,
                # Wrong-PIN counter; the session's DC is closed after
                # MAX_AUTH_FAILS to force a fresh handshake (rate-limits
                # brute-force).
                'auth_fails': 0,
                # Direct-bias relay gate (see _add_ice_candidate): relay
                # candidates from the connector are held here until a direct
                # pair has had RELAY_GRACE to connect.
                'buffered_relay': [],     # held relay candidates
                'saw_direct': False,      # any host/srflx candidate seen yet?
                'relay_gate_task': None,  # the grace timer task
                'relay_resolved': False,  # relay decision final (injected or suppressed)
                # Reaped by _drop_peer: in-flight request tasks, WS bridge
                # readers by stream, local WebSockets by stream, and each
                # ASGI request's disconnect event.
                'tasks': set(),
                'ws_tasks': {},
                'ws_conns': {},
                'disconnects': set(),
                'auth_busy': False,       # a PIN check is in flight
            }

            @channel.on("open")
            def on_open():
                self._log_connection_type(pc, turn_ips)
                peer = self.peers.get(client_id)
                if peer is None or peer['pc'] is not pc:
                    return
                nonce = peer.get('verify_nonce')
                if not nonce:
                    if self.debug:
                        print(f"No bidirectional-verify nonce for {client_id}, closing")
                    self._spawn(self._drop_peer(client_id, pc))
                    return
                # First stream-0 frame: hash(nonce) so the browser knows the
                # device actually decrypted the payload (and so possesses
                # the private key for the UID's pubkey).
                self._send_control(channel, {
                    "type": "verify_nonce_hash",
                    "hash": base64.b64encode(hashlib.sha256(nonce).digest()).decode('ascii'),
                })

            @channel.on("message")
            async def on_message(msg, cid=client_id):
                await self.handle_datachannel_message(channel, msg, cid)

            # The session is a single channel, so once it closes the peer
            # is done. Waiting for connectionState would take until ICE
            # consent runs out when the browser just goes away.
            @channel.on("close")
            def on_close(cid=client_id, this_pc=pc):
                self._spawn(self._drop_peer(cid, this_pc))

            @pc.on("connectionstatechange")
            def on_conn_state(cid=client_id, this_pc=pc):
                if this_pc.connectionState in ("closed", "failed"):
                    self._spawn(self._drop_peer(cid, this_pc))

            @pc.on("iceconnectionstatechange")
            def on_ice_state(cid=client_id, this_pc=pc):
                # Once ICE has a working pair, the relay decision is final: if
                # we got here before the grace fired, we connected on a direct
                # pair (the only candidates aioice was given), so the buffered
                # relay candidates are dropped, never fed to aioice.
                if this_pc.iceConnectionState not in ("connected", "completed"):
                    return
                peer = self.peers.get(cid)
                if peer is None or peer.get('pc') is not this_pc:
                    return
                peer['relay_resolved'] = True
                peer['buffered_relay'] = []
                task = peer.get('relay_gate_task')
                if task is not None and not task.done():
                    task.cancel()

            # Create and send offer
            await self._create_and_send_offer(ws, pc, client_id)

        except Exception as e:
            print(f"Error handling request: {e}")
            traceback.print_exc()

    async def _create_and_send_offer(self, ws, pc, client_id):
        """Gather ICE candidates and send the offer to the browser."""
        # aiortc's setLocalDescription waits for ICE gathering, so the
        # local description already carries every candidate.
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        if self.peers.get(client_id, {}).get('pc') is not pc:
            return  # dropped or replaced while gathering
        if self.debug:
            print(f"ICE gathering complete for {client_id}")

        # Get the SDP with all candidates included
        local = pc.localDescription

        # Build stream metadata map (mid -> name)
        streams = self._build_stream_metadata(pc)

        # Send Offer to browser via signaling server
        response = {
            "type": "offer",
            "sdp": local.sdp,
            "client_id": client_id,
            "streams": streams,
        }
        challenge = self.peers.get(client_id, {}).get('challenge')
        if challenge:
            response["challenge"] = base64.b64encode(challenge).decode('ascii')
        if self.program_name:
            response["device_name"] = self.program_name
        await ws.send(json.dumps(response))
        if self.debug:
            print(f"Sent offer with ICE candidates for {client_id}, streams: {streams}")

    def _log_connection_type(self, pc, turn_ips):
        """Check if connection is using TURN relay and log the result.

        Path: pc.sctp (SCTP) -> .transport (DTLS) -> .transport (ICE) -> ._connection
        """
        try:
            ice = pc.sctp.transport.transport
            pair = ice._connection._nominated.get(1)
            if pair:
                local_type = pair.local_candidate.type
                remote_type = pair.remote_candidate.type
                # "relay" type means this side allocated a TURN relay.
                # But when the *remote* side relays through TURN, we
                # discover the relay address via connectivity checks and
                # it shows as "prflx" -- so also check the IP directly.
                is_relay = (local_type == "relay" or remote_type == "relay" or
                            pair.remote_candidate.host in turn_ips or
                            pair.local_candidate.host in turn_ips)
                if is_relay:
                    print("Client connected (via TURN relay)")
                else:
                    print(f"Client connected (direct: {local_type}/{remote_type})")
            else:
                print("Client connected")
        except Exception as e:
            print(f"Client connected (could not check ICE type: {e})")

    def _build_stream_metadata(self, pc):
        """Build stream metadata from peer connection transceivers."""
        custom_streams = self.get_stream_metadata()
        streams = {}

        for transceiver in pc.getTransceivers():
            if transceiver.sender and transceiver.sender.track:
                mid = transceiver.mid
                if mid is not None:
                    mid_str = str(mid)
                    if mid_str in custom_streams:
                        streams[mid_str] = custom_streams[mid_str]
                    else:
                        track_kind = transceiver.sender.track.kind
                        if track_kind == 'video':
                            streams[mid_str] = 'video'
                        elif track_kind == 'audio':
                            streams[mid_str] = 'audio'

        return streams

    async def handle_answer(self, websocket, message):
        """Handle answer from browser: run bidirectional verify, then set the remote description.

        The browser rides an RSA-OAEP-encrypted {fp, nonce, code, challenge}
        payload on the answer. We decrypt with the device's private key,
        check the access code, confirm the payload names this connection's
        challenge and the fingerprint in the SDP (a rogue relay rewriting
        SDPs would mismatch), and stash the nonce so the data-channel `open`
        handler can reply with sha256(nonce). All of that happens before
        setRemoteDescription, as on the ESP32, so a payload that fails never
        gets as far as DTLS: the peer is dropped instead.
        """
        from .identity import decrypt_oaep
        try:
            client_id = message.get('client_id')
            peer = self.peers.get(client_id)
            if peer is None:
                if self.debug:
                    print(f"Unknown client_id in answer: {client_id}")
                return
            pc = peer['pc']

            sdp_source = message['sdp']
            if isinstance(sdp_source, str) and sdp_source.strip().startswith('{'):
                try:
                    sdp_json = json.loads(sdp_source)
                    sdp_val = sdp_json.get('sdp', sdp_source)
                except json.JSONDecodeError:
                    sdp_val = sdp_source
            else:
                sdp_val = sdp_source

            # The challenge is spent by this answer whatever happens to it.
            issued = peer.pop('challenge', None)

            encrypted_b64 = message.get('encrypted_request')
            if not encrypted_b64:
                print(f"Missing encrypted_request from browser ({client_id}), "
                      f"bidirectional verify required")
                await self._drop_peer(client_id, pc)
                return

            try:
                ciphertext = base64.b64decode(encrypted_b64)
                plaintext = decrypt_oaep(self.private_key, ciphertext)
                req = json.loads(plaintext.decode('utf-8'))
                if not isinstance(req, dict):
                    raise ValueError("payload is not an object")
                nonce = base64.b64decode(req['nonce'])
                claimed_code = req.get('code', '')
                if not isinstance(claimed_code, str):
                    raise ValueError("code is not a string")
            except Exception as e:
                print(f"Could not decrypt/parse encrypted_request from {client_id}: {e}")
                await self._drop_peer(client_id, pc)
                return

            # Check the access code before anything else, so a wrong code
            # never reveals whether the fingerprint matched. Constant-time
            # compare to avoid leaking the code via timing.
            if not hmac.compare_digest(claimed_code.encode('utf-8'), self.code.encode('utf-8')):
                browser_ip = peer.get('browser_ip') or '?'
                print(f"Bad access code from {client_id} (browser_ip={browser_ip}), "
                      f"rejecting connection")
                await self._drop_peer(client_id, pc)
                await self._send_peer_error(websocket, client_id, "bad_code")
                return

            # Bound to this connection: the answer's own fingerprint, and the
            # challenge this connection's offer issued. aiortc's DTLS then
            # holds the connection to the fingerprint in the SDP.
            try:
                _check_binding(req, _extract_dtls_fingerprint(sdp_val), issued)
            except VerifyError as e:
                print(f"Rejecting {client_id}: {e}")
                await self._drop_peer(client_id, pc)
                return

            peer['verify_nonce'] = nonce
            if self.debug:
                print(f"Bidirectional verify payload decrypted OK for {client_id}")

            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp_val, type="answer"))
            if self.debug:
                print(f"Set remote description with answer for {client_id}")

        except Exception as e:
            print(f"Error handling answer: {e}")
            traceback.print_exc()

    async def _send_peer_error(self, ws, client_id, reason):
        """Tell one connector why it was refused, the way the ESP32 does.

        The server forwards {type, client_id, message} to that connector,
        which maps the short code to its own wording (signaling.md
        section 5)."""
        try:
            await ws.send(json.dumps({"type": "error", "client_id": client_id, "message": reason}))
        except Exception as e:
            print(f"Could not tell {client_id} about {reason}: {e}")

    async def _drop_peer(self, client_id, pc=None):
        """Forget a peer and release everything it holds.

        Cancels its relay gate, WS bridge readers and in-flight requests,
        wakes any ASGI app waiting on a disconnect, closes its local
        WebSockets, removes half-received uploads, and closes the peer
        connection. With pc given, only drops the peer if it's still that
        connection, so a late event can't take down a newer session.
        Safe to call more than once.
        """
        peer = self.peers.get(client_id)
        if peer is None or (pc is not None and peer.get('pc') is not pc):
            return
        del self.peers[client_id]

        current = asyncio.current_task()
        tasks = [peer.get('relay_gate_task'), *peer.get('ws_tasks', {}).values(),
                 *peer.get('tasks', ())]
        for task in tasks:
            if task is not None and task is not current and not task.done():
                task.cancel()
        for event in peer.get('disconnects', ()):
            event.set()

        for req in peer.get('pending_requests', {}).values():
            try:
                req['temp_file'].close()
                os.unlink(req['temp_path'])
            except OSError:
                pass
        peer.get('pending_requests', {}).clear()

        ws_conns = list(peer.get('ws_conns', {}).values())
        peer.get('ws_conns', {}).clear()
        for ws in ws_conns:
            try:
                await ws.close()
            except Exception:
                pass

        if peer.get('pc') is not None:
            try:
                await peer['pc'].close()
            except Exception:
                pass
        if self.debug:
            print(f"Dropped peer {client_id}")

    # -- WebSocket bridging --------------------------------------------------

    async def _handle_ws_open(self, channel, stream_id, request, peer, client_id=None):
        """Handle a WebSocket open request (SYN with type 'websocket')."""
        if not self.ws_target:
            # No target configured, send FIN to reject
            channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, 0))
            return

        pathname = request.get('pathname', '/')
        uri = f"ws://{self.ws_target}{pathname}"

        if self.debug:
            print(f"WS open: {pathname} (stream={stream_id})")

        # Forward cookies so the target app can identify the session.
        # Without this, session timeouts fire because WebSocket messages
        # don't touch the session (e.g. OctoPrint's 15-min timeout).
        extra_headers = {}
        cookies = request.get('cookies')
        if cookies:
            extra_headers['Cookie'] = cookies

        try:
            ws = await websockets.connect(uri, ping_interval=None,
                                          additional_headers=extra_headers)
        except Exception as e:
            print(f"WS connect failed: {pathname} -> {e}")
            if channel.readyState == "open":
                channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, 0))
            return

        if channel.readyState != "open" or self.peers.get(client_id) is not peer:
            # The session ended while we were connecting.
            await ws.close()
            return
        peer.setdefault('ws_conns', {})[stream_id] = ws
        limit, sctp = self._get_backpressure_params(client_id)

        # Send SYN ack to browser (tells ws-shim the connection is open)
        channel.send(struct.pack('<IHH', stream_id, FLAG_SYN, 0))

        if self.debug:
            print(f"WS opened: {pathname} (stream={stream_id})")

        # Read from local WS, forward to browser as DAT frames
        async def ws_reader():
            close_code = 1006   # default if we don't get a clean ConnectionClosed
            close_reason = ''
            try:
                async for msg in ws:
                    if isinstance(msg, str):
                        data = b'\x00' + msg.encode('utf-8')  # 0 = text
                    else:
                        data = b'\x01' + msg  # 1 = binary
                    # The data channel caps messages at SWSP_CHUNK_SIZE, so a
                    # large WS message (e.g. OctoPrint's >64KB state push) must
                    # be split. Non-final chunks carry FLAG_MORE; the browser
                    # reassembles them into one WS message. len(chunk) always
                    # fits the 16-bit length field. (Type byte rides in chunk 0.)
                    for off in range(0, len(data), SWSP_CHUNK_SIZE):
                        chunk = data[off:off + SWSP_CHUNK_SIZE]
                        flags = FLAG_DAT
                        if off + SWSP_CHUNK_SIZE < len(data):
                            flags |= FLAG_MORE
                        frame = struct.pack('<IHH', stream_id, flags, len(chunk)) + chunk
                        if not await self._send_with_backpressure(channel, frame, limit, sctp):
                            return
            except websockets.exceptions.ConnectionClosed as e:
                close_code = e.code or 1006
                close_reason = e.reason or ''
            except Exception as e:
                close_reason = f'reader exception: {e}'
                if self.debug:
                    print(f"WS reader error (stream={stream_id}): {e}")
            finally:
                # FIN payload: JSON {code, reason} so the page can surface the
                # actual close code from the upstream WS instead of synthesizing
                # 1006. Bootstrap parses this and emits it on the ws-closed
                # event to ws-shim.
                if channel.readyState == "open":
                    fin_meta = json.dumps({'code': close_code, 'reason': close_reason}).encode('utf-8')
                    channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, len(fin_meta)) + fin_meta)
                peer['ws_conns'].pop(stream_id, None)
                peer.setdefault('ws_tasks', {}).pop(stream_id, None)
                if self.debug:
                    print(f"WS closed: {pathname} (stream={stream_id}) code={close_code} reason={close_reason!r}")

        peer.setdefault('ws_tasks', {})[stream_id] = asyncio.ensure_future(ws_reader())

    async def _abort_ws_reassembly(self, peer, stream_id, why):
        """Drop one stream that exceeded a reassembly bound.

        Stream-local on purpose: the offending WebSocket is closed and its
        buffer released, while every other stream on the session keeps running.
        The peer is authenticated end to end before any SWSP traffic flows, so
        this is a bound against a buggy or compromised client rather than an
        expected condition -- but "expected" is not a safe assumption to build
        an unbounded buffer on.
        """
        peer.get('ws_rx', {}).pop(stream_id, None)
        ws = peer.get('ws_conns', {}).pop(stream_id, None)
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self.debug:
            print(f"WS reassembly aborted (stream={stream_id}): {why}")

    async def _handle_ws_frame(self, channel, stream_id, flags, payload, peer):
        """Handle a DAT or FIN frame for an active WebSocket stream."""
        ws = peer.get('ws_conns', {}).get(stream_id)
        if not ws:
            return

        if flags & FLAG_FIN:
            # Browser closed the WebSocket
            await ws.close()
            peer['ws_conns'].pop(stream_id, None)
            peer.get('ws_rx', {}).pop(stream_id, None)
            return

        if len(payload) < 1:
            return

        # The browser splits a large WS message into <=chunk-size DAT frames,
        # with FLAG_MORE on every non-final chunk. Reassemble before writing so
        # the message boundary is preserved (the type byte is in the first chunk).
        rx = peer.setdefault('ws_rx', {})
        if flags & FLAG_MORE:
            buf = rx.get(stream_id)
            if buf is None:
                if len(rx) >= MAX_WS_REASSEMBLY_STREAMS:
                    await self._abort_ws_reassembly(
                        peer, stream_id,
                        f"too many partial messages ({len(rx)})")
                    return
                buf = bytearray()
                rx[stream_id] = buf
            # Summed rather than tracked in a counter: the dict is bounded by
            # MAX_WS_REASSEMBLY_STREAMS, so this is cheap, and a counter would
            # have to be kept correct across every teardown path.
            pending = sum(len(b) for b in rx.values())
            if (len(buf) + len(payload) > MAX_WS_REASSEMBLY
                    or pending + len(payload) > MAX_WS_REASSEMBLY_TOTAL):
                await self._abort_ws_reassembly(
                    peer, stream_id, "message exceeded the reassembly limit")
                return
            buf.extend(payload)
            return
        if stream_id in rx:
            buf = rx.pop(stream_id)
            buf.extend(payload)
            payload = bytes(buf)

        # Parse type byte + message
        type_byte = payload[0]
        data = payload[1:]

        try:
            if type_byte == 0:
                await ws.send(data.decode('utf-8'))
            else:
                await ws.send(data)
        except Exception as e:
            if self.debug:
                print(f"WS write failed (stream={stream_id}): {e}")
            await ws.close()

    def _send_control(self, channel, msg, fin=False):
        """Send a control message on streamId 0."""
        payload = json.dumps(msg).encode('utf-8')
        flags = FLAG_SYN | FLAG_FIN if fin else FLAG_SYN
        channel.send(struct.pack('<IHH', 0, flags, len(payload)) + payload)

    # SWSP v3 wire-protocol version. Sent in `ready` payloads so clients
    # know what to expect on the data channel. The frame format is
    # unchanged from v2; v3 adds typed SYNs and capability negotiation.
    SWSP_VERSION = 3

    # Stream types this adapter knows how to handle. Sent back in the
    # `ready` payload as `caps`. Clients use this to gracefully degrade
    # when a feature isn't supported by the listener.
    SWSP_CAPS = ['http', 'websocket']

    def _send_ready(self, channel):
        """Send the SWSP v3 ready handshake (caps + server_version + routing).

        `routing` tells the browser bootstrap how to interpret the first
        segment of the device path in the URL fragment. For a WSGI/ASGI
        adapter (this class) the device *is* the app; the entire path
        belongs to the app's routes, and there is no target segment.
        Bitbangproxy declares "target-prefix" instead.
        """
        self._send_control(channel, {
            "type": "ready",
            "caps": list(self.SWSP_CAPS),
            "server_version": self.SWSP_VERSION,
            "routing": "direct",
        }, fin=True)

    async def _handle_control_message(self, channel, payload, client_id=None):
        """Handle control messages on streamId 0 (connect/auth handshake)."""
        try:
            msg = json.loads(payload.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return

        if msg.get('type') == 'connect':
            path = msg.get('path', '/')
            client_caps = msg.get('caps')      # SWSP v3, optional
            client_version = msg.get('version')  # SWSP v3, optional
            if self.debug:
                print(f"Connect handshake: path={path}"
                      + (f" caps={client_caps}" if client_caps else "")
                      + (f" v{client_version}" if client_version else ""))

            # Store the connect path for PIN callback
            if client_id and client_id in self.peers:
                self.peers[client_id]['connect_path'] = path

            if self._pin_required(path):
                self._send_control(channel, {"type": "auth_required"})
            else:
                # No PIN required: the handshake is complete with the
                # connect message. Mark the peer authenticated BEFORE
                # ready goes out so a fast client that pipelines a SYN
                # right after seeing ready doesn't race the flag.
                if client_id and client_id in self.peers:
                    self.peers[client_id]['authenticated'] = True
                self._send_ready(channel)

        elif msg.get('type') == 'auth':
            peer = self.peers.get(client_id) if client_id else None
            if peer is not None:
                # aiortc runs each message as its own task, so without this
                # pipelined guesses would all wait out the delay at once.
                if peer.get('auth_busy'):
                    if self.debug:
                        print("Ignoring auth while another is being checked")
                    return
                peer['auth_busy'] = True
            try:
                await self._handle_auth(channel, msg.get('pin', ''), peer, client_id)
            finally:
                if peer is not None:
                    peer['auth_busy'] = False

    async def _handle_auth(self, channel, pin, peer, client_id):
        """Check a PIN from stream 0 and answer with auth_result."""
        if not isinstance(pin, str):
            pin = ''
        path = peer.get('connect_path', '/') if peer is not None else '/'

        if self._verify_pin(path, pin):
            print("PIN auth succeeded")
            # Set authenticated BEFORE sending the result, same
            # ordering reason as for connect. Keep the PIN too: every
            # stream is checked against its own path, so a PIN-free
            # page can't fetch a protected one (see _path_allowed).
            if peer is not None:
                peer['authenticated'] = True
                peer['pin'] = pin
            self._send_control(channel, {"type": "auth_result", "success": True}, fin=True)
            # The browser's handshake loop waits for `ready` after a
            # successful auth_result; without this it hangs.
            self._send_ready(channel)
            return

        fails = 0
        if peer is not None:
            peer['auth_fails'] += 1
            fails = peer['auth_fails']
        print(f"PIN auth failed ({fails}/{MAX_AUTH_FAILS})")
        # Same intentional pause as the Go side's pinFailDelay: bounds an
        # attacker's rate without meaningfully hurting a human who mistyped.
        await asyncio.sleep(PIN_FAIL_DELAY)
        if channel.readyState != "open":
            return
        self._send_control(channel, {"type": "auth_result", "success": False}, fin=True)
        # After too many wrong PINs, tear down the session; further
        # guesses then require a brand-new WebRTC handshake.
        if fails >= MAX_AUTH_FAILS:
            print("Too many failed PIN attempts, closing connection")
            await self._drop_peer(client_id, peer.get('pc'))

    def _count_unauth_live(self):
        """Number of currently-live sessions that haven't authenticated.
        Counts only peers whose connection is still up, so a session on its
        way out frees its slot even before _drop_peer has reaped it."""
        return sum(
            1 for p in self.peers.values()
            if not p.get('authenticated')
            and p.get('pc') is not None
            and p['pc'].connectionState not in ('closed', 'failed')
        )

    def _pin_required(self, path='/'):
        """Check if PIN auth is required for this path."""
        if self._pin_callback:
            return not self._pin_callback(path, '')
        return self.pin is not None

    def _path_allowed(self, peer, path):
        """Whether this session may open a stream to ``path``.

        Passing the PIN check at ``connect`` covers that one path. With a
        pin_callback, other paths can have other rules, so each stream is
        checked against its own path, using the PIN the session entered
        (if any)."""
        if not self._pin_required(path):
            return True
        return self._verify_pin(path, peer.get('pin', ''))

    def _verify_pin(self, path, pin):
        """Verify PIN. Returns True if valid.

        Constant-time comparison using hmac.compare_digest over fixed-
        length SHA-256 digests of both sides. This closes two side
        channels that the previous `pin == self.pin` had:

        * timing leak from Python's `==` short-circuiting on first
          mismatched character;
        * length leak from comparing strings of unequal length
          (compare_digest returns False instantly when lengths differ).

        Combined with the 2-second pinFailDelay-style sleep on failed
        auth (see _handle_auth), this bounds an attacker's
        effective rate at ~30 attempts/minute, sequentially, with no
        timing side channel.

        The pin_callback path is user-supplied code and so out of our
        hands — but anyone implementing a custom checker that does
        plain `==` is welcome to switch to hmac.compare_digest too.
        """
        if self._pin_callback:
            return self._pin_callback(path, pin)
        if self.pin is None:
            return False
        want = hashlib.sha256(self.pin.encode('utf-8')).digest()
        got = hashlib.sha256(pin.encode('utf-8')).digest()
        return hmac.compare_digest(want, got)

    async def handle_datachannel_message(self, channel, message, client_id):
        """Handle SWSP binary request from browser and send SWSP response."""
        if not isinstance(message, bytes):
            print("Received non-binary message on http channel (unexpected)")
            return

        try:
            # Parse 8-byte SWSP header
            stream_id = int.from_bytes(message[0:4], 'little')
            flags = int.from_bytes(message[4:6], 'little')
            length = int.from_bytes(message[6:8], 'little')
            payload = message[8:8+length]

            # StreamId 0 is reserved for control messages (connect/ready/auth)
            if stream_id == 0:
                if flags & FLAG_SYN:
                    await self._handle_control_message(channel, payload, client_id)
                return

            peer = self.peers.get(client_id)
            if not peer:
                return

            # SECURITY: gate every non-stream-0 frame on a completed
            # control handshake. Without this check, an attacker who
            # has the DTLS channel up (post bidirectional-verify) but
            # who has not sent `connect` / `auth` can open application
            # streams directly — bypassing PIN. The matching Go fix
            # lives in internal/session/session.go handleSYN/handleBody.
            if not peer.get('authenticated', False):
                print(f"Rejecting frame on stream {stream_id}: session not authenticated "
                      f"(auth bypass attempt? client={client_id})")
                if flags & FLAG_SYN:
                    self._send_error_response(channel, stream_id, "unauthenticated")
                return

            pending = peer['pending_requests']

            # Check if this is a WebSocket stream (DAT/FIN for active WS)
            ws_conns = peer.get('ws_conns', {})
            if stream_id in ws_conns and not (flags & FLAG_SYN):
                await self._handle_ws_frame(channel, stream_id, flags, payload, peer)
                return

            # SYN flag indicates new request
            if flags & FLAG_SYN:
                request = json.loads(payload.decode('utf-8'))

                # SWSP v3 dispatches on the SYN's `type` field. v2 HTTP
                # SYNs omit it; treat missing as "http" for compatibility.
                stream_type = request.get('type') or 'http'

                # The PIN rules see the path without its query, so a callback
                # that compares paths can't be dodged with "/admin?x=1".
                path = request.get('pathname', '/').split('?', 1)[0]
                if not self._path_allowed(peer, path):
                    print(f"Refusing {path}: it needs a PIN this session hasn't entered")
                    if stream_type == 'websocket':
                        # A SYN would read as "opened", so a socket is
                        # refused with a FIN carrying its close code.
                        fin = json.dumps({'code': 1008, 'reason': 'PIN required'}).encode('utf-8')
                        channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, len(fin)) + fin)
                    else:
                        self._send_error_response(channel, stream_id,
                                                  "Reload this page to enter its PIN",
                                                  status=403)
                    return

                if stream_type == 'websocket':
                    await self._handle_ws_open(channel, stream_id, request, peer, client_id)
                    return
                if stream_type != 'http':
                    # Unknown stream type — send a 500 error response so the
                    # client doesn't hang waiting for SYN/DAT/FIN frames.
                    error_msg = f"unsupported stream type: {stream_type}"
                    error_json = json.dumps({
                        "status": 500,
                        "headers": {"Content-Type": "text/plain"},
                    }).encode('utf-8')
                    channel.send(struct.pack('<IHH', stream_id, FLAG_SYN, len(error_json)) + error_json)
                    body = error_msg.encode('utf-8')
                    channel.send(struct.pack('<IHH', stream_id, 0, len(body)) + body)
                    channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, 0))
                    return

                if flags & FLAG_FIN:
                    # SYN|FIN: complete request in one frame (no body)
                    await self._run_request(peer, channel, stream_id, request, None, client_id)
                else:
                    # SYN only: expect body frames to follow
                    content_len = request.get('contentLength', 0)
                    temp_file = tempfile.NamedTemporaryFile(delete=False)
                    pending[stream_id] = {
                        'meta': request,
                        'temp_file': temp_file,
                        'temp_path': temp_file.name,
                        'bytes': 0,
                        'start': time.time(),
                        'content_len': content_len,
                        'filename': None
                    }

            elif stream_id in pending:
                req_data = pending[stream_id]

                # Write body chunks to temp file
                if length > 0:
                    req_data['temp_file'].write(payload)
                    req_data['bytes'] += length

                    # Extract filename from first chunk (multipart header)
                    if req_data['filename'] is None and req_data['bytes'] == length:
                        filename = self._extract_multipart_filename(payload)
                        req_data['filename'] = filename or 'unknown'
                        size_str = self._format_size(req_data['content_len'])
                        print(f"Upload started: {req_data['filename']} ({size_str})")

                    # Update progress bar
                    total = req_data['content_len']
                    if total > 1024 * 1024:
                        elapsed = time.time() - req_data['start']
                        self._print_upload_progress(req_data['bytes'], total, elapsed)

                if flags & FLAG_FIN:
                    # Request complete - process it
                    req_data = pending.pop(stream_id)
                    elapsed = time.time() - req_data['start']
                    speed = req_data['bytes'] / elapsed / (1024 * 1024) if elapsed > 0 else 0
                    filename = req_data.get('filename', 'unknown')

                    # Clear progress bar and print completion
                    if req_data['content_len'] > 1024 * 1024:
                        sys.stdout.write('\r' + ' ' * 80 + '\r')
                    print(f"Upload complete: {filename} ({self._format_size(req_data['bytes'])}) in {elapsed:.1f}s @ {speed:.1f} MB/s")

                    # Seek to beginning for reading
                    req_data['temp_file'].seek(0)

                    # Update content length with actual bytes received
                    meta = req_data['meta']
                    if req_data['bytes'] > 0:
                        meta['contentLength'] = req_data['bytes']

                    try:
                        await self._run_request(peer, channel, stream_id, meta,
                                                req_data['temp_file'], client_id)
                    finally:
                        req_data['temp_file'].close()
                        try:
                            os.unlink(req_data['temp_path'])
                        except OSError:
                            pass

        except Exception as e:
            print(f"Error handling datachannel message: {e}")
            traceback.print_exc()

    async def _run_request(self, peer, channel, stream_id, request, body, client_id):
        """Run one request, registered on the peer so _drop_peer can cancel it."""
        task = asyncio.current_task()
        tasks = peer.setdefault('tasks', set())
        tasks.add(task)
        try:
            await self._handle_swsp_request(channel, stream_id, request, body, client_id=client_id)
        finally:
            tasks.discard(task)

    async def _handle_swsp_request(self, channel, stream_id, request, body=None, client_id=None):
        """Process SWSP request - subclasses must implement."""
        raise NotImplementedError("Subclasses must implement _handle_swsp_request")

    def _fail_stream(self, channel, stream_id, error_msg, headers_sent):
        """End a stream after the app failed. Once the response SYN is out a
        second one would be a protocol error, so then only a FIN goes."""
        if channel.readyState != "open":
            return
        if headers_sent:
            channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, 0))
        else:
            self._send_error_response(channel, stream_id, error_msg)

    def _send_error_response(self, channel, stream_id, error_msg, status=500):
        """Send an error response, a 500 unless told otherwise."""
        error_json = json.dumps({
            "status": status,
            "headers": {"Content-Type": "text/plain"}
        }).encode('utf-8')
        channel.send(struct.pack('<IHH', stream_id, FLAG_SYN, len(error_json)) + error_json)
        if status == 500:
            error_msg = f"Internal Server Error: {error_msg}"
        error_body = error_msg.encode('utf-8')
        channel.send(struct.pack('<IHH', stream_id, FLAG_DAT, len(error_body)) + error_body)
        channel.send(struct.pack('<IHH', stream_id, FLAG_FIN, 0))

    def _log_download(self, pathname):
        """Log download requests."""
        if '/download' in pathname:
            if 'path=' in pathname:
                query = pathname.split('?', 1)[1] if '?' in pathname else ''
                params = urllib.parse.parse_qs(query)
                if 'path' in params:
                    filename = params['path'][0].split('/')[-1]
                    print(f"Download of {filename} requested")
                    return
            print("Download requested")

    def _get_backpressure_params(self, client_id):
        """Get the backpressure high-water mark and SCTP transport for a peer.

        The limit covers the app buffer plus SCTP in-flight, so it is a send
        window and not just a memory bound: throughput cannot exceed
        limit/RTT, and anything held beyond the bandwidth-delay product is
        pure added latency for everything else sharing the channel. 1 MB sits
        at or under the BDP of an ordinary path, so a download stops queueing
        ahead of the wire without costing throughput. It matches the CLI
        (bytestream.MaxBufferedAmount) and SWSP v4's per-stream window.

        On Windows, aiortc's pure-Python SCTP floods the shared UDP socket,
        causing ICE consent checks (RFC 7675) to fail after ~30s. That needs a
        much tighter backlog, which costs throughput on a distant peer -- but
        a stalled session costs more.
        """
        pc = self.peers.get(client_id, {}).get('pc') if client_id else None
        sctp = pc.sctp if pc and hasattr(pc, 'sctp') and pc.sctp else None

        if sys.platform == 'win32' and sctp:
            limit = 128 * 1024
        else:
            limit = 1024 * 1024

        return limit, sctp

    async def _send_with_backpressure(self, channel, frame, limit, sctp):
        """Send a frame, waiting while the buffer is too full.

        Returns False, without sending, if the channel closes first."""
        while channel.readyState == "open":
            flight = sctp._flight_size if sctp else 0
            if channel.bufferedAmount + flight <= limit:
                channel.send(frame)
                return True
            await asyncio.sleep(0.01)
        return False

    def _extract_multipart_filename(self, data):
        """Extract filename from multipart form data header."""
        try:
            header = data[:500].decode('utf-8', errors='ignore')
            match = re.search(r'filename="([^"]+)"', header)
            if match:
                return match.group(1)
        except Exception:
            pass
        return None

    def _format_size(self, size):
        """Format file size for display."""
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size < 1024:
                return f"{size:.1f} {unit}" if unit != 'B' else f"{size} {unit}"
            size /= 1024
        return f"{size:.1f} PB"

    def _print_upload_progress(self, received, total, elapsed):
        """Print upload progress bar that updates in place."""
        speed = received / elapsed if elapsed > 0 else 0
        speed_mb = speed / (1024 * 1024)
        received_mb = received / (1024 * 1024)
        total_mb = total / (1024 * 1024)
        pct = received / total if total > 0 else 0
        bar_width = 30
        filled = int(bar_width * pct)
        bar = '=' * filled + '>' + ' ' * (bar_width - filled - 1) if filled < bar_width else '=' * bar_width
        line = f"\rUpload: [{bar}] {received_mb:.1f}/{total_mb:.1f} MB ({pct*100:.0f}%) @ {speed_mb:.1f} MB/s"
        sys.stdout.write(line)
        sys.stdout.flush()

    def _print_progress(self, sent, total, start_time, done=False):
        """Print a progress bar that updates in place."""
        elapsed = time.time() - start_time
        speed = sent / elapsed if elapsed > 0 else 0
        speed_mb = speed / (1024 * 1024)
        sent_mb = sent / (1024 * 1024)
        total_mb = total / (1024 * 1024)

        if total > 0:
            pct = sent / total
            bar_width = 30
            filled = int(bar_width * pct)
            bar = '=' * filled + '>' + ' ' * (bar_width - filled - 1)
            line = f"\r[{bar}] {sent_mb:.1f}/{total_mb:.1f} MB ({pct*100:.0f}%) @ {speed_mb:.1f} MB/s"
        else:
            line = f"\r{sent_mb:.1f} MB @ {speed_mb:.1f} MB/s"

        if done:
            sys.stdout.write('\r' + ' ' * 80 + '\r')
            print(f"Sent {sent_mb:.1f} MB in {elapsed:.1f}s ({speed_mb:.1f} MB/s)")
        else:
            sys.stdout.write(line)
            sys.stdout.flush()

    async def close(self):
        """Close all peer connections and cleanup resources."""
        for client_id in list(self.peers):
            await self._drop_peer(client_id)

    def run(self):
        """Run the signaling loop (blocking)."""
        try:
            asyncio.run(self.connect())
        except KeyboardInterrupt:
            # Suppress noisy shutdown warnings from asyncio and aiortc threads
            import logging
            logging.getLogger('asyncio').setLevel(logging.CRITICAL)
            threading.excepthook = lambda args: None
            print("\nShutting down...")


class BitBangWSGI(BitBangBase):
    """BitBang adapter for WSGI apps (Flask, Django)."""

    # Frames the WSGI thread may have queued ahead of the data channel.
    WSGI_QUEUE_FRAMES = 64

    async def _handle_swsp_request(self, channel, stream_id, request, body=None, client_id=None):
        """Process SWSP request through WSGI app.

        The WSGI app runs in a thread so that blocking generators (e.g. SSE
        with time.sleep) don't stall the asyncio event loop. The thread hands
        frames to the loop with call_soon_threadsafe, and a semaphore holds
        it to WSGI_QUEUE_FRAMES ahead of the sender. When the stream ends
        early (channel closed, peer dropped) the thread sees the cancelled
        flag at its next frame, stops, and closes the app's iterable.
        """
        method = request.get('method', 'GET')
        pathname = request.get('pathname', '/')
        content_type = request.get('contentType', '')
        content_length = request.get('contentLength', 0)
        headers = request.get('headers', {})

        if self.debug:
            print(f"SWSP request: {method} {pathname} (stream={stream_id})")

        self._log_download(pathname)

        limit, sctp = self._get_backpressure_params(client_id)

        loop = asyncio.get_running_loop()
        frames_q = asyncio.Queue()
        slots = threading.Semaphore(self.WSGI_QUEUE_FRAMES)
        cancelled = threading.Event()
        _DONE = object()

        def push(item):
            try:
                loop.call_soon_threadsafe(frames_q.put_nowait, item)
            except RuntimeError:
                pass  # the loop is gone, nobody is listening

        def produce_frames():
            """Run the WSGI app in a thread, handing frames to the loop."""
            frames = self._stream_wsgi_response(stream_id, method, pathname, body,
                                                content_type, content_length, headers)
            try:
                for frame in frames:
                    slots.acquire()
                    if cancelled.is_set():
                        break
                    push(frame)
            except Exception as e:
                push(e)
            finally:
                try:
                    frames.close()  # runs the app's result.close()
                except Exception as e:
                    print(f"WSGI close failed: {e}")
                push(_DONE)

        threading.Thread(target=produce_frames, daemon=True).start()

        headers_sent = False
        try:
            while True:
                item = await frames_q.get()
                if item is _DONE:
                    break
                if isinstance(item, Exception):
                    raise item
                slots.release()
                if not await self._send_with_backpressure(channel, item, limit, sctp):
                    break
                headers_sent = True  # the first frame is the response SYN

        except Exception as e:
            print(f"Error handling SWSP request: {e}")
            traceback.print_exc()
            self._fail_stream(channel, stream_id, str(e), headers_sent)
        finally:
            cancelled.set()
            slots.release()  # wake the thread if it's waiting for a slot

    def _stream_wsgi_response(self, stream_id, method, pathname, body=None, content_type='', content_length=0, headers=None):
        """Generator that yields SWSP frames from WSGI response."""
        headers_set = []

        def start_response(status, response_headers, exc_info=None):
            headers_set[:] = [status, response_headers]
            return lambda s: None

        # Parse path and query string
        if '?' in pathname:
            path_info, query_string = pathname.split('?', 1)
        else:
            path_info = pathname
            query_string = ''

        if not path_info.startswith('/'):
            path_info = '/' + path_info

        # Handle different body types for wsgi.input
        if body is None:
            wsgi_input = io.BytesIO(b'')
        elif hasattr(body, 'read'):
            wsgi_input = body
        else:
            wsgi_input = io.BytesIO(body)

        environ = {
            'REQUEST_METHOD': method,
            'PATH_INFO': path_info,
            'QUERY_STRING': query_string,
            'SERVER_NAME': self.server,
            'SERVER_PORT': '443',
            'HTTP_HOST': self.server,
            'wsgi.url_scheme': 'https',
            'wsgi.input': wsgi_input,
            'wsgi.errors': sys.stderr,
            'CONTENT_TYPE': content_type,
            'CONTENT_LENGTH': str(content_length) if content_length else '',
        }

        # Inject request headers into WSGI environ (HTTP_* keys per WSGI spec).
        # This forwards cookies, authorization, and other headers from the SW.
        if headers:
            for key, value in headers.items():
                wsgi_key = 'HTTP_' + key.upper().replace('-', '_')
                if wsgi_key == 'HTTP_CONTENT_TYPE':
                    environ['CONTENT_TYPE'] = value
                elif wsgi_key == 'HTTP_CONTENT_LENGTH':
                    environ['CONTENT_LENGTH'] = value
                else:
                    environ[wsgi_key] = value

        result = self.app(environ, start_response)

        try:
            status_str, headers_list = headers_set
            status_code = int(status_str.split()[0]) if isinstance(status_str, str) else int(status_str)

            # Build headers dict, preserving multiple Set-Cookie values as
            # an array (the SW cookie jar handles both string and array).
            resp_headers = {}
            set_cookies = []
            for key, value in headers_list:
                if key.lower() == 'set-cookie':
                    set_cookies.append(value)
                else:
                    resp_headers[key] = value
            if len(set_cookies) == 1:
                resp_headers['Set-Cookie'] = set_cookies[0]
            elif len(set_cookies) > 1:
                resp_headers['Set-Cookie'] = set_cookies

            total_bytes = int(resp_headers.get('Content-Length', 0))

            # SYN frame with headers
            header_json = json.dumps({"status": status_code, "headers": resp_headers}).encode('utf-8')
            yield struct.pack('<IHH', stream_id, FLAG_SYN, len(header_json)) + header_json

            # DAT frames with body chunks
            bytes_sent = 0
            start_time = time.time()
            last_update = 0
            show_progress = total_bytes > 1024 * 1024

            for data in result:
                if isinstance(data, str):
                    data = data.encode('utf-8')
                for i in range(0, len(data), SWSP_CHUNK_SIZE):
                    chunk = data[i:i+SWSP_CHUNK_SIZE]
                    yield struct.pack('<IHH', stream_id, FLAG_DAT, len(chunk)) + chunk
                    bytes_sent += len(chunk)

                    now = time.time()
                    if show_progress and now - last_update >= 0.1:
                        last_update = now
                        self._print_progress(bytes_sent, total_bytes, start_time)

            # FIN frame
            yield struct.pack('<IHH', stream_id, FLAG_FIN, 0)

            if show_progress:
                self._print_progress(bytes_sent, total_bytes, start_time, done=True)

        finally:
            if hasattr(result, 'close'):
                result.close()


class BitBangASGI(BitBangBase):
    """BitBang adapter for ASGI apps (FastAPI, Starlette)."""

    # Size of each http.request message when feeding an upload to the app.
    ASGI_BODY_CHUNK = 64 * 1024

    async def _handle_swsp_request(self, channel, stream_id, request, body=None, client_id=None):
        """Process SWSP request through ASGI app."""
        method = request.get('method', 'GET')
        pathname = request.get('pathname', '/')
        content_type = request.get('contentType', '')
        content_length = request.get('contentLength', 0)
        req_headers = request.get('headers', {})

        if self.debug:
            print(f"SWSP request: {method} {pathname} (stream={stream_id})")

        self._log_download(pathname)

        limit, sctp = self._get_backpressure_params(client_id)

        # Set when the response is done or the session goes away; the app's
        # receive() then returns http.disconnect.
        disconnected = asyncio.Event()
        peer = self.peers.get(client_id)
        disconnects = peer.setdefault('disconnects', set()) if peer is not None else set()
        disconnects.add(disconnected)

        headers_sent = False
        try:
            frames = self._stream_asgi_response(stream_id, method, pathname, body, content_type,
                                                content_length, req_headers, disconnected)
            async with contextlib.aclosing(frames):
                async for frame in frames:
                    if not await self._send_with_backpressure(channel, frame, limit, sctp):
                        break
                    headers_sent = True  # the first frame is the response SYN

        except Exception as e:
            print(f"Error handling SWSP request: {e}")
            traceback.print_exc()
            self._fail_stream(channel, stream_id, str(e), headers_sent)
        finally:
            disconnected.set()
            disconnects.discard(disconnected)

    async def _stream_asgi_response(self, stream_id, method, pathname, body=None, content_type='',
                                    content_length=0, req_headers=None, disconnected=None):
        """Async generator that yields SWSP frames from ASGI response.

        Frames are yielded as the ASGI app produces them, so streaming
        responses (SSE, chunked transfer) work correctly. `disconnected`
        is set by the caller when the session goes away.
        """
        if disconnected is None:
            disconnected = asyncio.Event()

        # Parse path and query string
        if '?' in pathname:
            path_info, query_string = pathname.split('?', 1)
        else:
            path_info = pathname
            query_string = ''

        if not path_info.startswith('/'):
            path_info = '/' + path_info

        # Build ASGI scope headers from forwarded request headers
        headers = []
        if req_headers:
            for key, value in req_headers.items():
                headers.append((key.lower().encode(), value.encode()))
        # Override content-type and content-length from SWSP metadata
        if content_type:
            headers = [(k, v) for k, v in headers if k != b'content-type']
            headers.append((b'content-type', content_type.encode()))
        if content_length:
            headers = [(k, v) for k, v in headers if k != b'content-length']
            headers.append((b'content-length', str(content_length).encode()))

        scope = {
            'type': 'http',
            # 2.4: send() after the client has gone raises (an OSError),
            # which Starlette takes as a disconnect.
            'asgi': {'version': '3.0', 'spec_version': '2.4'},
            'http_version': '1.1',
            'method': method,
            'path': path_info,
            'query_string': query_string.encode(),
            'headers': headers,
            'server': (self.server, 443),
        }

        # The body goes to the app in chunks, so an upload spooled to a
        # temp file is never read into memory whole. One chunk is read
        # ahead to know whether more_body is true.
        if body is None:
            body = b''
        if hasattr(body, 'read'):
            reader = body
        else:
            reader = io.BytesIO(body)
        next_chunk = None
        body_done = False

        async def receive():
            nonlocal next_chunk, body_done
            if not body_done:
                chunk = next_chunk if next_chunk is not None else reader.read(self.ASGI_BODY_CHUNK)
                next_chunk = reader.read(self.ASGI_BODY_CHUNK) if chunk else b''
                body_done = not next_chunk
                return {'type': 'http.request', 'body': chunk, 'more_body': not body_done}
            await disconnected.wait()
            return {'type': 'http.disconnect'}

        # Queue for frames produced by the ASGI send() callback.
        # The ASGI app pushes frames as it produces body chunks;
        # the outer async generator yields them to the caller.
        frame_queue = asyncio.Queue(maxsize=64)
        _DONE = object()

        bytes_sent = 0
        start_time = time.time()
        last_update = 0
        total_bytes = 0
        show_progress = False

        async def send(message):
            nonlocal total_bytes, show_progress, bytes_sent, last_update
            if disconnected.is_set():
                raise OSError("client disconnected")
            if message['type'] == 'http.response.start':
                resp_headers = {}
                set_cookies = []
                for k, v in message.get('headers', []):
                    name, value = k.decode(), v.decode()
                    if name.lower() == 'set-cookie':
                        set_cookies.append(value)
                    else:
                        resp_headers[name] = value
                if len(set_cookies) == 1:
                    resp_headers['Set-Cookie'] = set_cookies[0]
                elif len(set_cookies) > 1:
                    resp_headers['Set-Cookie'] = set_cookies

                total_bytes = int(resp_headers.get('content-length', 0))
                show_progress = total_bytes > 1024 * 1024

                # SYN frame with headers
                status_code = message['status']
                header_json = json.dumps({"status": status_code, "headers": resp_headers}).encode('utf-8')
                await frame_queue.put(struct.pack('<IHH', stream_id, FLAG_SYN, len(header_json)) + header_json)

            elif message['type'] == 'http.response.body':
                chunk = message.get('body', b'')
                if chunk:
                    for i in range(0, len(chunk), SWSP_CHUNK_SIZE):
                        part = chunk[i:i+SWSP_CHUNK_SIZE]
                        await frame_queue.put(struct.pack('<IHH', stream_id, FLAG_DAT, len(part)) + part)
                        bytes_sent += len(part)

                        now = time.time()
                        if show_progress and now - last_update >= 0.1:
                            last_update = now
                            self._print_progress(bytes_sent, total_bytes, start_time)

                # If more_body is False (or absent), this is the last chunk,
                # and the response counts as sent.
                if not message.get('more_body', False):
                    await frame_queue.put(_DONE)
                    disconnected.set()

        # Run the ASGI app as a task so we can yield frames as they arrive
        async def run_app():
            # The end marker is awaited rather than put_nowait, so a full
            # queue can't lose it. Not on cancellation though: then the
            # consumer has stopped reading, and a put on a full queue would
            # wait forever.
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await frame_queue.put(e)
            await frame_queue.put(_DONE)

        app_task = asyncio.create_task(run_app())

        try:
            while True:
                item = await frame_queue.get()
                if item is _DONE:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            app_task.cancel()
            try:
                await app_task
            except asyncio.CancelledError:
                pass

        # FIN frame
        yield struct.pack('<IHH', stream_id, FLAG_FIN, 0)

        if show_progress:
            self._print_progress(bytes_sent, total_bytes, start_time, done=True)
