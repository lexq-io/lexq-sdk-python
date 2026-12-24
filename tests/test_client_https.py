"""Calls over TLS to a local server, whose certificate a test authority signs.

The openssl command makes the authority and the certificate each time the tests run, so no key
is kept in the repository.
"""

import itertools
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Callable
from typing import Any

from fake_lexq import FakeLexq, client_for, decision

import lexq

AUTHORITY = """\
[req]
distinguished_name = name
prompt = no
x509_extensions = authority

[name]
CN = LexQ SDK test authority

[authority]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
"""

REQUEST = """\
[req]
distinguished_name = name
prompt = no

[name]
CN = localhost
"""

# Only localhost: a call to 127.0.0.1 gets a certificate for another host.
EXTENSIONS = """\
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def make_certificates(directory: str) -> tuple[str, str, str]:
    """The authority's certificate, and the server's certificate and key, as file paths."""

    def path(name: str) -> str:
        return os.path.join(directory, name)

    for name, text in (("authority.cnf", AUTHORITY), ("request.cnf", REQUEST), ("server.ext", EXTENSIONS)):
        with open(path(name), "w", encoding="ascii") as file:
            file.write(text)
    new_key = ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out"]
    commands = [
        [*new_key, path("authority.key")],
        ["openssl", "req", "-x509", "-new", "-key", path("authority.key"), "-config", path("authority.cnf"), "-days", "2", "-out", path("authority.pem")],
        [*new_key, path("server.key")],
        ["openssl", "req", "-new", "-key", path("server.key"), "-config", path("request.cnf"), "-out", path("server.csr")],
        [
            "openssl", "x509", "-req", "-in", path("server.csr"), "-CA", path("authority.pem"), "-CAkey", path("authority.key"),
            "-set_serial", "1", "-days", "2", "-extfile", path("server.ext"), "-out", path("server.pem"),
        ],
    ]
    for command in commands:
        subprocess.run(command, check=True, capture_output=True)
    return path("authority.pem"), path("server.pem"), path("server.key")


class Records:
    """The server's end of one TLS connection, which hands over the bytes of each TLS record instead
    of sending them."""

    def __init__(self, conn: socket.socket, context: ssl.SSLContext) -> None:
        self.conn = conn
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.incoming, self.outgoing, server_side=True)

    def wait_for(self, step: Any) -> Any:
        """What step returns once the client has sent the records it needs."""
        while True:
            try:
                return step()
            except ssl.SSLWantReadError:
                self.conn.sendall(self.outgoing.read())
                received = self.conn.recv(65536)
                if not received:
                    raise EOFError from None
                self.incoming.write(received)

    def request(self) -> None:
        """Waits for a whole request, whose body is {"facts":{}}."""
        text = b""
        while not text.endswith(b'\r\n\r\n{"facts":{}}'):
            text += self.wait_for(lambda: self.tls.read(65536))

    def record(self, text: bytes) -> bytes:
        self.tls.write(text)
        return self.outgoing.read()


def answer(trace_id: str, pad: str = "") -> bytes:
    body = '{"result":"SUCCESS","data":{"traceId":"%s","executedAt":"now","totalProcessingTimeMs":1,"pad":"%s"}}' % (trace_id, pad)
    return f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()


def half_a_record(records: Records, trace_id: str) -> tuple[bytes, bytes]:
    """The answer with the first half of the TLS record of one that nobody asked for, and the rest
    of that record."""
    first, second = records.record(answer(trace_id)), records.record(answer("unasked"))
    return first + second[: len(second) // 2], second[len(second) // 2 :]


def one_record(records: Records, trace_id: str) -> tuple[bytes, bytes]:
    """The answer and one that nobody asked for in one TLS record. Before Python 3.14, the client
    reads 8,192 bytes at once, so it reads this answer and leaves the rest of the record in TLS."""
    asked = answer(trace_id, "x" * (8000 + 8192 - len(answer(trace_id, "x" * 8000))))
    assert len(asked) == 8192
    return records.record(asked + answer("unasked")), b""


def start_with_the_answer(records: Records, trace_id: str) -> tuple[bytes, bytes]:
    """The answer and the start of one that nobody asked for in one TLS record, and the record with
    the rest of that one."""
    unasked = answer("unasked")
    return records.record(answer(trace_id) + unasked[:17]), records.record(unasked[17:])


def call(client: lexq.LexqClient) -> Any:
    return client.execute("g", {}, fallback=lambda e: e)


class HttpsTest(unittest.TestCase):
    directory: tempfile.TemporaryDirectory[str]
    authority: str
    server: ssl.SSLContext

    @classmethod
    def setUpClass(cls) -> None:
        cls.directory = tempfile.TemporaryDirectory()
        cls.authority, certificate, key = make_certificates(cls.directory.name)
        cls.server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server.load_cert_chain(certificate, key)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.directory.cleanup()

    def trusting(self, base_url: str, **options: Any) -> lexq.LexqClient:
        """A client that also trusts the test authority, with every other TLS setting its own."""
        client = client_for(base_url, **options)
        client._context.load_verify_locations(cafile=self.authority)  # type: ignore[union-attr]
        return client

    def test_a_decision_arrives_over_tls_and_later_calls_reuse_the_connection(self) -> None:
        with FakeLexq(decision(), tls=self.server) as fake:
            client = self.trusting(fake.base_url)
            for _ in range(3):
                result = call(client)
                self.assertEqual((result.source, result.trace_id), ("lexq", "trace-1"))
            self.assertEqual((fake.connections, len(fake.received)), (1, 3))
            self.assertEqual(fake.received[0].headers["x-api-key"], "test-key-1")

    def test_a_part_of_an_answer_nobody_asked_for_reaches_no_call(self) -> None:
        def serve(listener: socket.socket, both: Callable[[Records, str], tuple[bytes, bytes]]) -> None:
            numbers = itertools.count(1)
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    try:
                        records = Records(conn, self.server)
                        records.wait_for(records.tls.do_handshake)
                        rest = b""
                        while True:
                            records.request()
                            now, later = both(records, f"asked-{next(numbers)}")
                            conn.sendall(rest + now)
                            rest = later
                    except (EOFError, OSError):
                        pass

        for both in (half_a_record, one_record, start_with_the_answer):
            with self.subTest(both.__name__), socket.create_server(("127.0.0.1", 0)) as listener:
                threading.Thread(target=serve, args=(listener, both), daemon=True).start()
                client = self.trusting(f"https://localhost:{listener.getsockname()[1]}", retries=False)
                results = [call(client) for _ in range(3)]
                self.assertEqual([result.source for result in results], ["lexq"] * 3)
                self.assertEqual([result.trace_id for result in results], ["asked-1", "asked-2", "asked-3"])

    def test_a_certificate_that_no_trusted_authority_signed_is_a_failed_connection(self) -> None:
        with FakeLexq(decision(), tls=self.server) as fake:
            caught = call(client_for(fake.base_url, retries=False)).error
            self.assertEqual((caught.reason, str(caught)), ("connection", "Could not reach LexQ: ssl.SSLCertVerificationError"))
            self.assertEqual(fake.received, [])

    def test_a_certificate_for_another_host_is_a_failed_connection(self) -> None:
        with FakeLexq(decision(), tls=self.server) as fake:
            elsewhere = fake.base_url.replace("https://localhost:", "https://127.0.0.1:")
            caught = call(self.trusting(elsewhere, retries=False)).error
            self.assertEqual((caught.reason, str(caught)), ("connection", "Could not reach LexQ: ssl.SSLCertVerificationError"))
            self.assertEqual(fake.received, [])


if __name__ == "__main__":
    unittest.main()
