# -*- coding: utf-8 -*-
"""Local HTTP Range streaming proxy for public Mega.nz video files.

Decrypts Mega AES-128-CTR streams on the fly with full HTTP Range seeking
support so Kodi can play Mega download/embed links directly without
downloading multi-GB temporary files to disk.
"""

from array import array
import base64
import ctypes
import json
import mimetypes
import re
import socket
import ssl
import struct
import threading
import time

try:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn
except ImportError:
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer
    from SocketServer import ThreadingMixIn

from six.moves import urllib_error, urllib_parse, urllib_request

try:
    from kodi_six import xbmc, xbmcgui
except ImportError:
    xbmc = None
    xbmcgui = None

MEGA_API_URL = 'https://g.api.mega.co.nz/cs?id=1'
MEGA_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
PROXY_PORT_PROPERTY = 'cumination.mega_proxy_port'
META_CACHE_TTL = 900  # 15 minutes
STREAM_CHUNK_SIZE = 65536

MEGA_URL_PATTERNS = (
    re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/(?:file|embed)/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)', re.IGNORECASE),
    re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/#!(?:[A-Za-z0-9_-]*?)([A-Za-z0-9_-]+)!([A-Za-z0-9_-]+)', re.IGNORECASE),
    re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/#!([A-Za-z0-9_-]+)!([A-Za-z0-9_-]+)', re.IGNORECASE),
)

_SSL_CONTEXT = ssl._create_unverified_context()


def _log(msg):
    if xbmc is not None:
        try:
            xbmc.log('@@@@Cumination MegaProxy: ' + str(msg), xbmc.LOGINFO)
            return
        except Exception:
            pass


def parse_mega_url(url):
    """Return (file_id, key_b64) from a Mega file/embed/legacy URL, or (None, None)."""
    if not url:
        return None, None
    for pat in (
        re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/(?:file|embed)/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)', re.IGNORECASE),
        re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/#!([A-Za-z0-9_-]+)!([A-Za-z0-9_-]+)', re.IGNORECASE),
    ):
        m = pat.search(url)
        if m:
            return m.group(1), m.group(2)
    return None, None


def _b64url_decode(s):
    s = s.replace('-', '+').replace('_', '/')
    pad = (-len(s)) % 4
    if pad:
        s += '=' * pad
    return base64.b64decode(s)


def derive_mega_key(key_b64):
    """Derive 16-byte AES-128 key and 8-byte CTR nonce from Mega URL key fragment."""
    raw = _b64url_decode(key_b64)
    if len(raw) < 32:
        raise ValueError('Invalid Mega key length: %d' % len(raw))
    k = struct.unpack('>8I', raw[:32])
    aes_key = struct.pack('>4I', k[0] ^ k[4], k[1] ^ k[5], k[2] ^ k[6], k[3] ^ k[7])
    nonce = struct.pack('>2I', k[4], k[5])
    return aes_key, nonce


# ---------------------------------------------------------------------------
# Fast AES-128-CTR / AES-128-CBC backends
# ---------------------------------------------------------------------------

class _OpenSSLCipherBackend(object):
    name = 'openssl-ctypes'

    def __init__(self, lib):
        self.lib = lib
        self.lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        self.lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        self.lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.EVP_aes_128_ctr.restype = ctypes.c_void_p
        self.lib.EVP_aes_128_cbc.restype = ctypes.c_void_p
        self.lib.EVP_DecryptInit_ex.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p
        ]
        self.lib.EVP_DecryptUpdate.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int
        ]
        self.lib.EVP_DecryptFinal_ex.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)
        ]

    def make_ctr_stream(self, key, nonce, block_counter):
        iv = nonce + struct.pack('>Q', block_counter)
        return _OpenSSLCTRStream(self.lib, key, iv)

    def decrypt_cbc_zero_iv(self, key, data):
        ctx = self.lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise RuntimeError('EVP_CIPHER_CTX_new failed')
        try:
            self.lib.EVP_DecryptInit_ex(ctx, self.lib.EVP_aes_128_cbc(), None, key, b'\x00' * 16)
            self.lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
            # Append one dummy block so OpenSSL/LibreSSL flushes the final real block regardless of padding buffering
            padded = data + (b'\x00' * 16)
            out = ctypes.create_string_buffer(len(padded) + 32)
            outlen = ctypes.c_int(0)
            self.lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(outlen), padded, len(padded))
            return out.raw[:min(outlen.value, len(data))]
        finally:
            self.lib.EVP_CIPHER_CTX_free(ctx)


class _OpenSSLCTRStream(object):
    def __init__(self, lib, key, iv):
        self._lib = lib
        self._ctx = lib.EVP_CIPHER_CTX_new()
        if not self._ctx:
            raise RuntimeError('EVP_CIPHER_CTX_new failed')
        self._lib.EVP_DecryptInit_ex(self._ctx, self._lib.EVP_aes_128_ctr(), None, key, iv)
        self._buf = ctypes.create_string_buffer(STREAM_CHUNK_SIZE + 32)
        self._buf_size = STREAM_CHUNK_SIZE + 32
        self._outlen = ctypes.c_int(0)

    def decrypt(self, data):
        n = len(data)
        if n == 0:
            return b''
        if n + 32 > self._buf_size:
            self._buf = ctypes.create_string_buffer(n + 32)
            self._buf_size = n + 32
        self._lib.EVP_DecryptUpdate(self._ctx, self._buf, ctypes.byref(self._outlen), data, n)
        return self._buf.raw[:self._outlen.value]

    def close(self):
        if self._ctx:
            self._lib.EVP_CIPHER_CTX_free(self._ctx)
            self._ctx = None


class _PyCryptodomeBackend(object):
    name = 'pycryptodome'

    def __init__(self, aes_mod):
        self._aes = aes_mod

    def make_ctr_stream(self, key, nonce, block_counter):
        cipher = self._aes.new(key, self._aes.MODE_CTR, nonce=nonce, initial_value=block_counter)
        return _SimpleStreamAdapter(cipher.decrypt)

    def decrypt_cbc_zero_iv(self, key, data):
        cipher = self._aes.new(key, self._aes.MODE_CBC, iv=b'\x00' * 16)
        return cipher.decrypt(data)


class _CryptographyBackend(object):
    name = 'cryptography'

    def __init__(self, cipher_cls, algorithms_mod, modes_mod):
        self._cipher_cls = cipher_cls
        self._algorithms = algorithms_mod
        self._modes = modes_mod

    def make_ctr_stream(self, key, nonce, block_counter):
        iv = nonce + struct.pack('>Q', block_counter)
        dec = self._cipher_cls(self._algorithms.AES(key), self._modes.CTR(iv)).decryptor()
        return _SimpleStreamAdapter(dec.update)

    def decrypt_cbc_zero_iv(self, key, data):
        dec = self._cipher_cls(self._algorithms.AES(key), self._modes.CBC(b'\x00' * 16)).decryptor()
        return dec.update(data) + dec.finalize()


class _SimpleStreamAdapter(object):
    def __init__(self, fn):
        self._fn = fn

    def decrypt(self, data):
        return self._fn(data)

    def close(self):
        pass


class _PurePythonCTRStream(object):
    def __init__(self, aes_obj, nonce, block_counter):
        self._aes = aes_obj
        self._nonce = nonce
        self._counter = block_counter
        self._ks_rem = b''

    def decrypt(self, data):
        if not data:
            return b''
        out = bytearray(len(data))
        pos = 0
        rem = self._ks_rem
        if rem:
            take = min(len(rem), len(data))
            for i in range(take):
                out[i] = data[i] ^ rem[i]
            pos = take
            self._ks_rem = rem[take:]
        n = len(data)
        while pos < n:
            blk = array('B', self._nonce + struct.pack('>Q', self._counter))
            self._counter += 1
            self._aes.encrypt_block(blk)
            ks = blk.tobytes()
            take = min(16, n - pos)
            for i in range(take):
                out[pos + i] = data[pos + i] ^ ks[i]
            if take < 16:
                self._ks_rem = ks[take:]
            pos += take
        return bytes(out)

    def close(self):
        pass


class _PurePythonBackend(object):
    name = 'pyaes-fallback'

    def __init__(self, pyaes_mod):
        self._pyaes = pyaes_mod

    def make_ctr_stream(self, key, nonce, block_counter):
        return _PurePythonCTRStream(self._pyaes.AES(key), nonce, block_counter)

    def decrypt_cbc_zero_iv(self, key, data):
        aes_obj = self._pyaes.AES(key)
        prev = bytearray(16)
        out = bytearray()
        for off in range(0, len(data), 16):
            ct = data[off:off + 16]
            if len(ct) < 16:
                break
            blk = array('B', ct)
            aes_obj.decrypt_block(blk)
            pt = bytes(blk[i] ^ prev[i] for i in range(16))
            out.extend(pt)
            prev = ct
        return bytes(out)


_CACHED_BACKEND = None
_BACKEND_LOCK = threading.Lock()


def _verify_backend(backend):
    """Verify AES-128-CTR against NIST SP 800-38A F.5.1 test vector."""
    key = bytes.fromhex('2b7e151628aed2a6abf7158809cf4f3c')
    nonce = bytes.fromhex('f0f1f2f3f4f5f6f7')
    ctr = struct.unpack('>Q', bytes.fromhex('f8f9fafbfcfdfeff'))[0]
    pt = bytes.fromhex('6bc1bee22e409f96e93d7e117393172a')
    expected = bytes.fromhex('874d6191b620e3261bef6864990db6ce')
    stream = backend.make_ctr_stream(key, nonce, ctr)
    try:
        actual = stream.decrypt(pt)
    finally:
        stream.close()
    return actual == expected


def get_aes_backend():
    global _CACHED_BACKEND
    if _CACHED_BACKEND is not None:
        return _CACHED_BACKEND
    with _BACKEND_LOCK:
        if _CACHED_BACKEND is not None:
            return _CACHED_BACKEND

        # 1. PyCryptodome / PyCrypto
        for mod_name in ('Cryptodome.Cipher.AES', 'Crypto.Cipher.AES'):
            try:
                parts = mod_name.split('.')
                mod = __import__(mod_name, fromlist=[parts[-1]])
                b = _PyCryptodomeBackend(mod)
                if _verify_backend(b):
                    _CACHED_BACKEND = b
                    _log('AES backend: ' + b.name)
                    return b
            except Exception:
                pass

        # 2. cryptography
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            b = _CryptographyBackend(Cipher, algorithms, modes)
            if _verify_backend(b):
                _CACHED_BACKEND = b
                _log('AES backend: ' + b.name)
                return b
        except Exception:
            pass

        # 3. OpenSSL libcrypto already loaded in process (Kodi / Python _ssl)
        candidates = [None]
        try:
            import _ssl
            if getattr(_ssl, '__file__', None):
                candidates.append(_ssl.__file__)
        except Exception:
            pass
        candidates.extend([
            'libkodi.so',
            'libcrypto.so',
            'libcrypto.so.3',
            'libcrypto.so.1.1',
            'libcrypto-3-x64.dll',
            'libcrypto-1_1-x64.dll',
        ])
        for lib_name in candidates:
            try:
                lib = ctypes.CDLL(lib_name)
                if getattr(lib, 'EVP_aes_128_ctr', None) and getattr(lib, 'EVP_aes_128_cbc', None):
                    b = _OpenSSLCipherBackend(lib)
                    if _verify_backend(b):
                        _CACHED_BACKEND = b
                        _log('AES backend: %s (%r)' % (b.name, lib_name))
                        return b
            except Exception:
                pass

        # 4. Pure-Python fallback bundled in Cumination
        from resources.lib.jscrypto import pyaes
        b = _PurePythonBackend(pyaes)
        _CACHED_BACKEND = b
        _log('AES backend: ' + b.name)
        return b


# ---------------------------------------------------------------------------
# Mega metadata resolution & caching
# ---------------------------------------------------------------------------

_META_CACHE = {}
_META_LOCK = threading.Lock()


def _decrypt_mega_attrs(at_b64, aes_key):
    try:
        enc = _b64url_decode(at_b64)
        backend = get_aes_backend()
        dec = backend.decrypt_cbc_zero_iv(aes_key, enc).rstrip(b'\x00')
        if dec.startswith(b'MEGA'):
            payload = dec[4:].decode('utf-8', errors='ignore')
            end_idx = payload.rfind('}')
            if end_idx != -1:
                payload = payload[:end_idx + 1]
            obj = json.loads(payload)
            return obj.get('n') or ''
    except Exception:
        pass
    return ''


def resolve_mega_file(file_id, key_b64, force_refresh=False):
    """Query Mega public API for direct CDN URL, size, and decrypted filename."""
    now = time.monotonic()
    if not force_refresh:
        with _META_LOCK:
            cached = _META_CACHE.get(file_id)
            if cached and (now - cached['fetched_at']) < META_CACHE_TTL and cached['key_b64'] == key_b64:
                return cached

    aes_key, nonce = derive_mega_key(key_b64)
    # Use v1 linear stream (v=2 returns RAID-5 striped shards across multiple gfs nodes)
    payload = json.dumps([{'a': 'g', 'g': 1, 'ssl': 1, 'p': file_id}]).encode('utf-8')
    req = urllib_request.Request(
        MEGA_API_URL,
        data=payload,
        headers={'Content-Type': 'application/json', 'User-Agent': MEGA_USER_AGENT},
    )
    resp = urllib_request.urlopen(req, timeout=15, context=_SSL_CONTEXT)
    try:
        raw = resp.read().decode('utf-8', errors='replace')
    finally:
        resp.close()

    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
        raise ValueError('Mega API returned error: %r' % (parsed,))

    info = parsed[0]
    raw_g = info.get('g')
    if isinstance(raw_g, list):
        dl_urls = [u for u in raw_g if isinstance(u, str) and u]
    elif isinstance(raw_g, str) and raw_g:
        dl_urls = [raw_g]
    else:
        dl_urls = []
    size = int(info.get('s') or 0)
    if not dl_urls or size <= 0:
        raise ValueError('Mega API missing download URL or size: %r' % (info,))

    filename = _decrypt_mega_attrs(info.get('at', ''), aes_key) or (file_id + '.mp4')
    meta = {
        'file_id': file_id,
        'key_b64': key_b64,
        'dl_url': dl_urls[0],
        'dl_urls': dl_urls,
        'size': size,
        'filename': filename,
        'aes_key': aes_key,
        'nonce': nonce,
        'fetched_at': now,
    }
    with _META_LOCK:
        _META_CACHE[file_id] = meta
    return meta


def probe_mega_stream(file_id, key_b64):
    """Verify Mega file metadata AND first 16 bytes across v2 mirrors (catches 509 quota)."""
    meta = resolve_mega_file(file_id, key_b64)
    mirrors = list(meta.get('dl_urls') or [meta['dl_url']])
    last_exc = None
    for idx, dl_url in enumerate(mirrors):
        probe_url = '{0}/0-15'.format(dl_url)
        req = urllib_request.Request(probe_url, headers={'User-Agent': MEGA_USER_AGENT})
        try:
            resp = urllib_request.urlopen(req, timeout=10, context=_SSL_CONTEXT)
            try:
                data = resp.read(16)
            finally:
                resp.close()
            if data:
                if idx > 0:
                    reordered = mirrors[idx:] + mirrors[:idx]
                    meta['dl_urls'] = reordered
                    meta['dl_url'] = reordered[0]
                return meta
        except urllib_error.HTTPError as exc:
            last_exc = exc
            if exc.code == 509:
                raise
        except Exception as exc:
            last_exc = exc
    raise ValueError('Mega probe failed across %d mirrors: %s' % (len(mirrors), last_exc))


def _parse_range_header(range_header, total_size):
    """Parse HTTP Range header -> (start, end) inclusive, or (None, None)."""
    if not range_header:
        return None, None
    m = re.match(r'bytes=(\d*)-(\d*)', range_header.strip(), re.IGNORECASE)
    if not m:
        return None, None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == '' and end_s == '':
        return None, None
    if start_s == '':
        suffix = int(end_s)
        if suffix <= 0:
            return None, None
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else (total_size - 1)
    if start >= total_size:
        return -1, -1
    end = min(end, total_size - 1)
    if end < start:
        return -1, -1
    return start, end


def _guess_mime(filename):
    low = (filename or '').lower()
    if low.endswith('.mp4') or low.endswith('.m4v'):
        return 'video/mp4'
    if low.endswith('.mkv'):
        return 'video/x-matroska'
    if low.endswith('.avi'):
        return 'video/x-msvideo'
    if low.endswith('.webm'):
        return 'video/webm'
    if low.endswith('.mov'):
        return 'video/quicktime'
    mime, _ = mimetypes.guess_type(filename or '')
    return mime or 'video/mp4'


# ---------------------------------------------------------------------------
# Threaded local HTTP Range server
# ---------------------------------------------------------------------------

class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _MegaRequestHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        # Suppress noisy per-request stderr logging
        pass

    def _parse_stream_path(self):
        parsed = urllib_parse.urlparse(self.path)
        path = parsed.path
        if path == '/health':
            return 'health', None, None
        parts = [p for p in path.split('/') if p]
        if len(parts) >= 3 and parts[0] == 'stream':
            return 'stream', urllib_parse.unquote(parts[1]), urllib_parse.unquote(parts[2])
        return None, None, None

    def do_HEAD(self):
        self._handle_request(send_body=False)

    def do_GET(self):
        self._handle_request(send_body=True)

    def _handle_request(self, send_body=True):
        kind, file_id, key_b64 = self._parse_stream_path()
        if kind == 'health':
            body = b'ok'
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return

        if kind != 'stream' or not file_id or not key_b64:
            self.send_error(404, 'Not Found')
            return

        try:
            meta = resolve_mega_file(file_id, key_b64)
        except Exception as exc:
            _log('Metadata error for %s: %s' % (file_id, exc))
            self.send_error(502, 'Mega metadata unavailable')
            return

        total_size = meta['size']
        mime_type = _guess_mime(meta['filename'])
        range_hdr = self.headers.get('Range')
        start, end = _parse_range_header(range_hdr, total_size)

        if range_hdr and start == -1:
            self.send_response(416)
            self.send_header('Content-Range', 'bytes */%d' % total_size)
            self.send_header('Content-Length', '0')
            self.send_header('Connection', 'close')
            self.end_headers()
            return

        if start is not None:
            status = 206
        else:
            status = 200
            start = 0
            end = total_size - 1

        content_len = end - start + 1

        if not send_body:
            self.send_response(status)
            self.send_header('Content-Type', mime_type)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(content_len))
            if status == 206:
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, total_size))
            self.send_header('Connection', 'close')
            self.end_headers()
            return

        block_idx = start // 16
        skip = start % 16
        aligned_start = start - skip

        upstream = None
        last_status = 502
        for attempt in range(2):
            mirrors = list(meta.get('dl_urls') or [meta['dl_url']])
            needs_refresh = False
            for dl_url in mirrors:
                range_url = '{0}/{1}-{2}'.format(dl_url, aligned_start, end)
                req = urllib_request.Request(range_url, headers={'User-Agent': MEGA_USER_AGENT})
                try:
                    upstream = urllib_request.urlopen(req, timeout=15, context=_SSL_CONTEXT)
                    break
                except urllib_error.HTTPError as exc:
                    last_status = 509 if exc.code == 509 else 502
                    if exc.code == 509:
                        _log('Upstream HTTP 509 (quota) for %s' % file_id)
                        self.send_error(509, 'Mega bandwidth quota exceeded')
                        return
                    if exc.code in (403, 404, 410):
                        needs_refresh = True
                    _log('Upstream HTTP %s on mirror for %s range %d-%d' % (exc.code, file_id, aligned_start, end))
                except Exception as exc:
                    _log('Upstream error on mirror for %s: %s' % (file_id, exc))

            if upstream is not None:
                break
            if needs_refresh and attempt == 0:
                try:
                    meta = resolve_mega_file(file_id, key_b64, force_refresh=True)
                    continue
                except Exception:
                    pass
            break

        if upstream is None:
            self.send_error(last_status, 'Mega upstream unavailable')
            return

        backend = get_aes_backend()
        ctr_stream = backend.make_ctr_stream(meta['aes_key'], meta['nonce'], block_idx)
        try:
            self.send_response(status)
            self.send_header('Content-Type', mime_type)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(content_len))
            if status == 206:
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, total_size))
            self.send_header('Connection', 'close')
            self.end_headers()

            remaining = content_len
            to_skip = skip
            while remaining > 0:
                chunk = upstream.read(STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                dec = ctr_stream.decrypt(chunk)
                if to_skip:
                    if len(dec) <= to_skip:
                        to_skip -= len(dec)
                        continue
                    dec = dec[to_skip:]
                    to_skip = 0
                if len(dec) > remaining:
                    dec = dec[:remaining]
                self.wfile.write(dec)
                remaining -= len(dec)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.error):
            # Normal when Kodi aborts probe/seek Range connections
            pass
        except Exception as exc:
            _log('Stream write error for %s: %s' % (file_id, exc))
        finally:
            ctr_stream.close()
            try:
                upstream.close()
            except Exception:
                pass


class MegaProxyServer(object):
    def __init__(self, host='127.0.0.1', port=0):
        self._server = _ThreadingHTTPServer((host, port), _MegaRequestHandler)
        self.host, self.port = self._server.server_address
        self._thread = None

    def start(self):
        # Warm up backend detection on startup
        try:
            get_aes_backend()
        except Exception as exc:
            _log('Backend init warning: %s' % exc)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={'poll_interval': 0.5})
        self._thread.daemon = True
        self._thread.start()
        if xbmcgui is not None:
            try:
                xbmcgui.Window(10000).setProperty(PROXY_PORT_PROPERTY, str(self.port))
            except Exception:
                pass
        _log('Started on http://%s:%d' % (self.host, self.port))
        return self.port

    def stop(self):
        if xbmcgui is not None:
            try:
                xbmcgui.Window(10000).clearProperty(PROXY_PORT_PROPERTY)
            except Exception:
                pass
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:
            pass
        _log('Stopped')


def get_running_proxy_port():
    """Return active proxy port from Kodi window property if healthy, else None."""
    if xbmcgui is None:
        return None
    try:
        raw = xbmcgui.Window(10000).getProperty(PROXY_PORT_PROPERTY)
    except Exception:
        return None
    if not raw or not str(raw).isdigit():
        return None
    port = int(raw)
    try:
        req = urllib_request.Request('http://127.0.0.1:%d/health' % port)
        resp = urllib_request.urlopen(req, timeout=1.5)
        try:
            ok = resp.read().strip() == b'ok'
        finally:
            resp.close()
        if ok:
            return port
    except Exception:
        return None
    return None


def build_proxy_url(mega_url, port=None, verify_probe=True):
    """Build local Kodi-playable HTTP URL for a Mega file/embed URL.

    Returns local proxy URL string, or None if proxy is unavailable or Mega
    returns an error/quota limit.
    """
    file_id, key_b64 = parse_mega_url(mega_url)
    if not file_id or not key_b64:
        return None
    if port is None:
        port = get_running_proxy_port()
    if not port:
        _log('Local proxy service not running')
        return None
    try:
        if verify_probe:
            meta = probe_mega_stream(file_id, key_b64)
        else:
            meta = resolve_mega_file(file_id, key_b64)
    except Exception as exc:
        _log('Mega resolve/probe failed for %s: %s' % (file_id, exc))
        return None
    safe_name = urllib_parse.quote(meta.get('filename') or (file_id + '.mp4'))
    return 'http://127.0.0.1:{0}/stream/{1}/{2}/{3}'.format(
        port,
        urllib_parse.quote(file_id),
        urllib_parse.quote(key_b64),
        safe_name,
    )
