"""Real-socket tests for the standalone HTTPS consumer. Requires OpenSSL and Terrane."""
import hashlib
import http.client
import os
from pathlib import Path
import queue
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

import test_proxy_context as websocket_helpers

PACKAGE = Path(__file__).resolve().parents[2]
FIXTURE = PACKAGE / 'https/tests/integration/https-fixture'
TERRANE = os.environ.get('TERRANE', 'terrane')


def openssl(*args, data=None):
    return subprocess.run(['openssl', *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True).stdout


def fingerprint(der):
    pem = ssl.DER_cert_to_PEM_cert(der).encode()
    key = openssl('x509', '-pubkey', '-noout', data=pem)
    spki = openssl('pkey', '-pubin', '-outform', 'DER', data=key)
    return 'spki-sha256-v1:' + hashlib.sha256(spki).hexdigest()


def make_ca(root, curve):
    ca, secret = root / 'ca.pem', root / 'ca.key'
    key = ['ec', '-pkeyopt', f'ec_paramgen_curve:{curve}'] if curve else ['rsa:2048']
    openssl('req', '-x509', '-newkey', *key, '-nodes', '-keyout', str(secret),
            '-out', str(ca), '-days', '1', '-subj', '/CN=Test CA',
            '-addext', 'basicConstraints=critical,CA:true',
            '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
            '-addext', 'subjectKeyIdentifier=hash')
    return ca, secret


def issue_chain(root, curve=None, digest='sha256'):
    ca, secret = make_ca(root, curve)
    key, csr, cert = root / 'key.pem', root / 'leaf.csr', root / 'leaf.pem'
    # The issuer's curve, not the leaf key, selects the signature verifier.
    leaf = ['ec', '-pkeyopt', 'ec_paramgen_curve:P-256'] if curve else ['rsa:2048']
    openssl('req', '-newkey', *leaf, '-nodes', '-keyout', str(key), '-out', str(csr),
            '-subj', '/CN=localhost')
    ext = root / 'ext'
    ext.write_text('subjectAltName=IP:127.0.0.1,DNS:localhost\n'
                   'basicConstraints=critical,CA:false\n'
                   'authorityKeyIdentifier=keyid:always\n'
                   'extendedKeyUsage=serverAuth\n')
    openssl('x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(secret),
            '-CAcreateserial', '-out', str(cert), '-days', '1', '-extfile', str(ext),
            f'-{digest}')
    chain = root / 'chain.pem'
    chain.write_bytes(cert.read_bytes() + ca.read_bytes())
    return ca, key, cert, chain


class Server:
    def __init__(self, binary, mode, name='127.0.0.1', maximum=0, deadline=0, extra=()):
        self.temp = tempfile.TemporaryDirectory(prefix='http-https-')
        self.root = Path(self.temp.name)
        self.errors = (self.root / 'stderr').open('w+')
        self.process = subprocess.Popen([str(binary), mode, '127.0.0.1:0', name,
                                         str(maximum), str(deadline), *map(str, extra)],
                                        cwd=self.root, stdout=subprocess.PIPE,
                                        stderr=self.errors, text=True, bufsize=1)
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line.rstrip('\n'))
        self.lines.put(None)

    def line(self, timeout=10):
        try:
            value = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError('fixture response timed out') from None
        if value is None:
            self.errors.flush()
            self.errors.seek(0)
            raise AssertionError(f'fixture exited ({self.process.poll()}): {self.errors.read()}')
        return value

    def start(self):
        address = self.line()
        host, port = address.rsplit(':', 1)
        self.address = (host, int(port))
        return address

    def command(self, command):
        temporary = self.root / 'command.tmp'
        temporary.write_text(command, encoding='ascii')
        temporary.replace(self.root / 'command')
        return self.line()

    def identity(self, command='identity'):
        status = self.command(command)
        if status not in ('identity', 'rotated'):
            return status
        return self.line(), int(self.line()), self.line()

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.process.stdout.close()
        self.errors.close()
        self.temp.cleanup()


def context(cafile=None):
    if cafile:
        return ssl.create_default_context(cafile=str(cafile))
    result = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    result.check_hostname = False
    result.verify_mode = ssl.CERT_NONE
    return result


def tls_socket(address, name='127.0.0.1', ctx=None):
    raw = socket.create_connection(address, timeout=4)
    try:
        return (ctx or context()).wrap_socket(raw, server_hostname=name)
    except BaseException:
        raw.close()
        raise


def request(address, secure=False, ctx=None, headers=None):
    cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    kwargs = {'timeout': 4}
    if secure:
        kwargs['context'] = ctx or context()
    conn = cls(*address, **kwargs)
    try:
        conn.request('GET', '/fixture/context', headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


class HTTPSIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run([TERRANE, 'build', str(FIXTURE)], capture_output=True,
                                text=True, timeout=600)
        if result.returncode:
            raise RuntimeError(result.stderr)
        cls.binary = Path(result.stdout.strip().splitlines()[-1]).resolve()

    def server(self, mode='generated', **kwargs):
        server = Server(self.binary, mode, **kwargs)
        self.addCleanup(server.close)
        server.start()
        return server

    def test_plain_and_generated_context_and_shutdown(self):
        for mode in ('plain', 'generated'):
            with self.subTest(mode=mode):
                server = self.server(mode)
                headers = {'Forwarded': 'for=198.51.100.8;proto=http;host=evil.invalid',
                           'X-Forwarded-For': '198.51.100.8',
                           'X-Forwarded-Proto': 'http', 'X-Forwarded-Host': 'evil.invalid'}
                status, body = request(server.address, mode != 'plain', headers=headers)
                scheme = 'http' if mode == 'plain' else 'https'
                self.assertEqual((status, body), (200, f'127.0.0.1|127.0.0.1|{scheme}|{scheme}://{server.address[0]}:{server.address[1]}/fixture/context'))
                self._shutdown(server, mode != 'plain')

    def _shutdown(self, server, tls=True):
        self.assertEqual(server.command('shutdown'), 'shutdown-requested')
        self._drained(server, tls)

    def _drained(self, server, tls=True):
        if tls:
            self.assertEqual(server.line(), 'inactive-after-shutdown')
        self.assertEqual(server.line(), 'drained')
        self.assertEqual(server.process.wait(timeout=5), 0)

    def test_generated_ip_dns_identity_and_rotation(self):
        for name in ('127.0.0.1', 'localhost'):
            with self.subTest(name=name):
                server = self.server(name=name)
                with tls_socket(server.address, name) as old:
                    old.sendall(b'GET /fixture/context HTTP/1.1\r\nHost: localhost\r\n\r\n')
                    response = http.client.HTTPResponse(old)
                    response.begin()
                    self.assertEqual(response.status, 200)
                    response.read()
                    cert = old.getpeercert(binary_form=True)
                    old_pin = fingerprint(cert)
                    identity = server.identity()
                    self.assertEqual(identity, (f'{server.address[0]}:{server.address[1]}', 1, old_pin))
                    self.assertEqual(server.identity('invalid'), 'rotate-error')
                    self.assertEqual(server.identity(), identity)
                    # Check the generated SAN against Python's actual hostname verifier.
                    with tempfile.NamedTemporaryFile(mode='w') as ca:
                        ca.write(ssl.DER_cert_to_PEM_cert(cert))
                        ca.flush()
                        with tls_socket(server.address, name, context(ca.name)) as unchanged:
                            self.assertEqual(unchanged.getpeercert(binary_form=True), cert)
                        with self.assertRaises(ssl.SSLCertVerificationError):
                            tls_socket(server.address, 'wrong.invalid', context(ca.name))
                    partial = socket.create_connection(server.address, timeout=4)
                    self.addCleanup(partial.close)
                    partial.sendall(b'\x16\x03')
                    # A later completed handshake puts the partial one on the
                    # old side of the rotation, not in the kernel accept queue.
                    self.assertEqual(request(server.address, True)[0], 200)
                    new_identity = server.identity('rotate')
                    try:
                        self.assertEqual(partial.recv(1), b'')
                    except ConnectionResetError:
                        pass
                    self.assertEqual(new_identity[:2], (identity[0], 2))
                    self.assertNotEqual(new_identity[2], old_pin)
                    self.assertEqual(server.identity(), new_identity)
                    with tls_socket(server.address, name) as fresh:
                        self.assertEqual(fingerprint(fresh.getpeercert(binary_form=True)), new_identity[2])
                    with tempfile.NamedTemporaryFile(mode='w') as ca:
                        ca.write(ssl.DER_cert_to_PEM_cert(cert))
                        ca.flush()
                        with self.assertRaises(ssl.SSLError):
                            tls_socket(server.address, name, context(ca.name))
                    try:
                        old.sendall(b'GET /fixture/context HTTP/1.1\r\nHost: localhost\r\n\r\n')
                        self.assertEqual(old.recv(1), b'')
                    except (ConnectionError, ssl.SSLError):
                        pass
                self._shutdown(server)

    def test_websocket_survives_rotation_and_connection_deadline(self):
        deadline_ms = 500
        server = self.server(deadline=deadline_ms)
        with tls_socket(server.address) as connection:
            frames = websocket_helpers.ProxyContextIntegrationTests
            connection.sendall(
                b'GET /events HTTP/1.1\r\nHost: localhost\r\n'
                b'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
                b'Sec-WebSocket-Version: 13\r\n\r\n')
            upgrade = bytearray()
            while not upgrade.endswith(b'\r\n\r\n'):
                chunk = connection.recv(1)
                self.assertTrue(chunk, 'connection ended before WebSocket upgrade')
                upgrade.extend(chunk)
            self.assertTrue(upgrade.startswith(b'HTTP/1.1 101 '), upgrade)
            frames.send_frame(connection, 1, b'before-rotation')
            self.assertEqual(frames.read_frame(connection), (1, b'before-rotation'))
            self.assertEqual(server.identity('rotate')[1], 2)
            frames.send_frame(connection, 1, b'after-rotation')
            self.assertEqual(frames.read_frame(connection), (1, b'after-rotation'))
            # Start counting after the upgrade, strictly later than acceptance.
            time.sleep(deadline_ms / 1000)
            frames.send_frame(connection, 1, b'after-deadline')
            self.assertEqual(frames.read_frame(connection), (1, b'after-deadline'))
            frames.send_frame(connection, 8, b'\x03\xe8')
            self.assertEqual(frames.read_frame(connection)[0], 8)
        self._shutdown(server)

    def test_http2_alpn_serves_request(self):
        server = self.server()
        ctx = context()
        ctx.set_alpn_protocols(['h2', 'http/1.1'])
        with tls_socket(server.address, ctx=ctx) as connection:
            self.assertEqual(connection.selected_alpn_protocol(), 'h2')
            cert = connection.getpeercert(binary_form=True)
        # ALPN above is covered even on hosts without HTTP/2-enabled curl.
        with self.subTest(client='curl'):
            curl = shutil.which('curl')
            if not curl or 'HTTP2' not in subprocess.check_output([curl, '--version'], text=True):
                self.skipTest('HTTP/2-enabled curl is required for the wire request')
            ca = server.root / 'server.pem'
            ca.write_text(ssl.DER_cert_to_PEM_cert(cert))
            url = f'https://{server.address[0]}:{server.address[1]}/fixture/context'
            result = subprocess.run([
                curl, '--http2', '--silent', '--show-error', '--max-time', '5',
                '--noproxy', '*', '--cacert', str(ca),
                '--write-out', '\n%{http_version} %{http_code}', url,
            ], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f'127.0.0.1|127.0.0.1|https|{url}\n2 200')
        self._shutdown(server)

    def _started_response(self, server):
        conn = http.client.HTTPSConnection(*server.address, context=context(), timeout=4)
        self.addCleanup(conn.close)
        conn.request('GET', '/slow')
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(len(b'started')), b'started')
        return response

    def test_shutdown_drains_started_https_response(self):
        server = self.server()
        response = self._started_response(server)
        self.assertEqual(server.command('shutdown'), 'shutdown-requested')
        # The callback has run. Wait for the accept loop to stop before
        # releasing the response, so a fast response cannot race shutdown.
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.create_connection(server.address, timeout=.2):
                    pass
            except (ConnectionRefusedError, ConnectionResetError):
                break
            if time.monotonic() >= deadline:
                self.fail('shutdown did not close the listener')
            time.sleep(.005)
        self.assertIsNone(server.process.poll(), 'shutdown did not wait for the response')
        (server.root / 'release').touch()
        self.assertEqual(response.read(), b'finished')
        self._drained(server)

    def test_rotation_interrupts_started_https_response(self):
        server = self.server()
        response = self._started_response(server)
        self.assertEqual(server.identity('rotate')[1], 2)
        with self.assertRaises((http.client.IncompleteRead, ConnectionError, ssl.SSLError)):
            response.read()
        self.assertEqual(request(server.address, True)[0], 200)
        self._shutdown(server)

    def _reject_pem(self, chain, key, reason=None):
        bad = Server(self.binary, 'pem', extra=(chain, key))
        self.addCleanup(bad.close)
        self.assertNotEqual(bad.process.wait(timeout=10), 0)
        self.assertIsNone(bad.lines.get(timeout=5))
        if reason:
            bad.errors.seek(0)
            self.assertIn(reason, bad.errors.read())

    def test_ecdsa_issuer_signatures(self):
        cases = (('P-256', 'sha256', True), ('P-384', 'sha512', True),
                 ('P-521', 'sha384', True), ('P-521', 'sha512', True),
                 ('P-521', 'sha512', False))
        for curve, digest, include_issuer in cases:
            with self.subTest(curve=curve, digest=digest, include_issuer=include_issuer), \
                    tempfile.TemporaryDirectory() as temp:
                ca, key, cert, chain = issue_chain(Path(temp), curve, digest)
                openssl('verify', '-CAfile', str(ca), str(cert))
                server = self.server('pem', extra=(chain if include_issuer else cert, key))
                self.assertEqual(request(server.address, True, context(ca))[0], 200)
                self._shutdown(server)

    def test_unsupported_and_invalid_ecdsa_signatures_are_distinct(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _, key, _, chain = issue_chain(root, 'P-256', 'sha224')
            self._reject_pem(chain, key, 'unsupported HTTPS certificate chain signature algorithm')
            ca, key, cert, chain = issue_chain(root, 'P-521', 'sha512')
            # Same subject and curve, different public key.
            make_ca(root, 'P-521')
            chain.write_bytes(cert.read_bytes() + ca.read_bytes())
            self._reject_pem(chain, key, 'invalid HTTPS certificate chain signature')

    def test_pem_chain_and_startup_rejections(self):
        with tempfile.TemporaryDirectory(prefix='http-pem-') as temp:
            root = Path(temp)
            ca, key, cert, chain = issue_chain(root)
            other = root / 'other.key'
            openssl('genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', str(other))
            server = self.server('pem', extra=(chain, key))
            with tls_socket(server.address, ctx=context(ca)) as live:
                self.assertEqual(server.identity()[2], fingerprint(live.getpeercert(binary_form=True)))
            self.assertEqual(request(server.address, True, context(ca))[0], 200)
            self.assertEqual(server.identity('rotate'), 'rotate-error')
            self.assertEqual(request(server.address, True, context(ca))[0], 200)
            self._shutdown(server)
            broken = root / 'broken.pem'
            broken.write_text('-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n')
            reversed_chain = root / 'reversed.pem'
            reversed_chain.write_bytes(ca.read_bytes() + cert.read_bytes())
            # A matching issuer name is not proof that the issuer signed this leaf.
            unrelated = root / 'other-ca.pem'
            openssl('req', '-x509', '-key', str(other), '-out', str(unrelated),
                    '-days', '1', '-subj', '/CN=Test CA', '-addext', 'basicConstraints=critical,CA:true')
            unrelated.write_bytes(cert.read_bytes() + unrelated.read_bytes())
            for chain, secret in ((root / 'missing', key), (cert, root / 'missing'), (cert, other),
                                  (broken, key), (reversed_chain, root / 'ca.key'), (unrelated, key)):
                self._reject_pem(chain, secret)

    def test_handshake_slots_deadline_plaintext_and_shutdown(self):
        server = self.server(maximum=2, deadline=500)
        with socket.create_connection(server.address, timeout=4) as stalled:
            stalled.sendall(b'\x16\x03')
            self.assertEqual(request(server.address, True)[0], 200)
            self.assertEqual(stalled.recv(1), b'')
        with socket.create_connection(server.address, timeout=4) as plain:
            plain.sendall(b'GET /fixture/context HTTP/1.1\r\nHost: localhost\r\n\r\n')
            try:
                self.assertNotIn(b'HTTP/', plain.recv(1024))
            except ConnectionResetError:
                pass
        self.assertEqual(request(server.address, True)[0], 200)
        self._shutdown(server)
        for maximum in (0, 1):
            server = self.server(maximum=maximum)
            with socket.create_connection(server.address, timeout=4) as stalled:
                stalled.sendall(b'\x16\x03')
                if maximum:
                    # A worker blocked on a handshake consumes the only slot.
                    with socket.create_connection(server.address, timeout=2) as queued:
                        queued.settimeout(.25)
                        with self.assertRaises(TimeoutError):
                            context().wrap_socket(queued, server_hostname='localhost')
                self._shutdown(server)
                try:
                    self.assertEqual(stalled.recv(1), b'')
                except ConnectionResetError:
                    pass


if __name__ == '__main__':
    unittest.main()
