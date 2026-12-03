"""Calls over TLS to a local server, whose certificate a test authority signs.

The openssl command makes the authority and the certificate each time the tests run, so no key
is kept in the repository.
"""

import os
import ssl
import subprocess
import tempfile
import unittest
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
