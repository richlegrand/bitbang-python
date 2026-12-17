# bitbang-python

[![Tests](https://github.com/richlegrand/bitbang-python/actions/workflows/tests.yml/badge.svg)](https://github.com/richlegrand/bitbang-python/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/bitbang)](https://pypi.org/project/bitbang/)
[![Python](https://img.shields.io/pypi/pyversions/bitbang)](https://pypi.org/project/bitbang/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

This is part of the [bitBang](https://github.com/richlegrand/bitbang) project.

**Turns your local Python web app into a URL you can open from anywhere.**

`bitbang` wraps a WSGI or ASGI app (Flask, FastAPI, Quart) and prints a URL and QR code. Open the URL in any browser and you're connected to the app -- peer-to-peer, end-to-end encrypted, with no account, no port forwarding. 

For remote access to a whole machine (shell, files, proxy) without writing code, see [bitbang-cli](https://github.com/richlegrand/bitbang-cli).


## Install

Python 3.10 or later.

```
pip install bitbang              # Linux / macOS
python -m pip install bitbang    # Windows (or any platform)
pip install "bitbang[fastapi]"   # adds FastAPI and uvicorn, for ASGI apps
pip install "bitbang[proxy]"     # adds aiohttp, for ReverseProxyASGI
```

## Quick test

```
bitbang-fileshare ~/Downloads            # Linux / macOS
python -m bitbang fileshare ~/Downloads  # Windows (or any platform)
```

This prints a URL and QR code. Anyone with the link can browse and download files directly from your machine, or upload files to the shared directory. To verify it works outside your local network, scan the QR code from a phone on cellular (turn off WiFi).

## Flask / FastAPI integration (or any WSGI / ASGI framework)

Take an existing app and give it a URL:

```python
# Flask
from bitbang import BitBangWSGI

app = Flask(__name__)
adapter = BitBangWSGI(app)
adapter.run()  # Prints QR code and public URL
```

```python
# FastAPI
from bitbang import BitBangASGI

app = FastAPI()
adapter = BitBangASGI(app)
adapter.run()  # Prints QR code and public URL
```

`bitbang/examples/` has a minimal version of each:

```
cd bitbang/examples/simple_fastapi && python3 app.py
cd bitbang/examples/simple_flask && python3 app.py
```

`simple_flask` also has variations showing a PIN, a per-path PIN callback,
uploads, a WebSocket, cookies and concurrent requests, and `sse_example`
streams server-sent events.

## Bundled apps

**Fileshare** shares local files without uploading them to a third-party service. Files transfer directly from your machine to the recipient, and the recipient can upload files back. It's also intended as an example of a simple bitBang application -- it's a straightforward Flask app.

```
bitbang-fileshare big_sourcetree.tar.gz       # Share a single file
bitbang-fileshare ~/Documents/project         # Share a directory (uploads enabled)
python -m bitbang fileshare c:\ide\files      # Windows
```

**Webcam** streams video from your webcam to a browser over WebRTC media channels -- an easy-to-set-up monitoring camera using a laptop, for example.

```
bitbang-webcam                  # Linux / macOS
python -m bitbang webcam        # Windows (or any platform)
```

## Python API

These options are available from the `BitBangWSGI` constructor (same options for `BitBangASGI`):

```python
adapter = BitBangWSGI(app,
    program_name=None,         # Identity name, e.g. 'fileshare'; shows in browser title
    server='bitba.ng',         # Signaling server (default: bitba.ng)
    ephemeral=False,           # Use a temporary identity (not saved to disk)
    identity_path=None,        # Use a specific identity file
    regenerate=False,          # Delete and regenerate identity
    debug=False,               # Verbose logging + browser debug UI (?debug)
    pin=None,                  # PIN string to protect access
    ice_servers=None,          # Custom TURN server config
)
```

For a PIN on some paths and not others, register a checker instead of `pin=`:

```python
@adapter.pin_callback
def check(path, pin):
    if not path.startswith('/admin'):
        return True             # no PIN needed here
    return pin == '1234'
```

It's called with `pin=''` to ask whether a path needs a PIN (return `True` to
skip the prompt), and again with whatever was entered. It takes precedence over
`pin=`.

WebSockets are bridged to a local server named by `ws_target`. Wrapping a
`ReverseProxyWSGI` or `ReverseProxyASGI` sets it to the proxy's target for you;
otherwise set it yourself:

```python
adapter.ws_target = 'localhost:8080'   # ws://localhost:8080/<path>
adapter.ws_target = False              # never bridge, even for a proxy
```

The adapter keeps quiet about transfers. For upload and download progress bars
on stdout, as `bitbang-fileshare` shows, set
`adapter.transfers = bitbang.transfers.ConsoleTransfers()`.

If your app uses argparse, `add_bitbang_args` and `bitbang_kwargs` wire up the standard CLI flags:

```python
from bitbang.adapter import BitBangWSGI, add_bitbang_args, bitbang_kwargs

parser = argparse.ArgumentParser()
parser.add_argument('path')
add_bitbang_args(parser)
args = parser.parse_args()

adapter = BitBangWSGI(app, **bitbang_kwargs(args, program_name='myapp'))
```

These options appear on the command line as:

```
--ephemeral              Use a temporary identity
--identity PATH          Use a specific identity file
--regenerate             Delete and regenerate identity
--server HOST            Signaling server hostname
--turn-url URL           TURN server URL (e.g. turn:myserver.com:3478)
--turn-user USER         TURN server username
--turn-credential PASS   TURN server credential
--pin PIN                PIN to protect access
--debug                  Enable verbose logging and browser debug UI
```

With `--debug`, the printed URL includes `?debug`, which activates a browser-side debug UI showing connection steps. Without it, the browser shows a simple "Loading..." while connecting.

### Identity and URLs

Each app gets its own persistent RSA keypair, stored at `~/.bitbang/<program_name>/identity.pem`. The public key hash becomes the app's 128-bit ID, used in its URL -- so the URL stays the same across restarts. Use `--regenerate` for a new URL, or `--ephemeral` for a one-time session.

### TURN

When a direct peer-to-peer connection isn't possible, `bitba.ng` provides a TURN relay, which carries only ciphertext. You can supply your own TURN server via the command-line options or the `ice_servers` constructor argument (browser-native WebRTC format). The defaults work fine for most setups.

## How it works

Browsers normally connect to web servers over a TCP socket. bitBang replaces this with a WebRTC data channel:

![bitBang Python block diagram](https://raw.githubusercontent.com/richlegrand/bitbang-python/refs/heads/main/assets/bitbang_python.png)

The signaling server brokers the WebRTC handshake, then has no further involvement and never sees application data. The full story -- architecture, trust model, and origin -- is in the [bitBang project README](https://github.com/richlegrand/bitbang), the [whitepaper](https://github.com/richlegrand/bitbang/blob/main/whitepaper.md), and [Minimal-Trust Signaling](https://github.com/richlegrand/bitbang/blob/main/trustless-signaling.md) document.

## License

MIT

## Contributing

Questions go in
[Discussions](https://github.com/richlegrand/bitbang/discussions). Issues and
pull requests are welcome.