"""How the client sends a call: the request, the group ID, the base URL, the API key, and where
the client refuses to start."""

import contextlib
import http.client
import importlib.metadata
import io
import json
import os
import socket
import ssl
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from fake_lexq import API_KEY, FakeLexq, client_for, decision, echo, error, raw_server

import lexq
from lexq import _contract


def no_fallback(error: lexq.LexqError) -> None:
    raise AssertionError(f"the fallback ran: {error}")


# A key and a password that only the constructor test below uses, so that finding either in a
# traceback means the client kept it there.
SECRET_KEY = "secret-key-7"
SECRET_PASSWORD = "secret-pass-9"


def reachable(error: BaseException) -> str:
    """The text of every local variable, and of every attribute of each local object, in every
    frame that the error or an error before it keeps, whatever __suppress_context__ says."""
    shown: list[str] = []
    pending: list[BaseException | None] = [error]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in visited:
            continue
        visited.add(id(current))
        shown.append(repr(current.args))
        trace = current.__traceback__
        while trace is not None:
            shown.append(trace.tb_frame.f_code.co_qualname)
            for value in trace.tb_frame.f_locals.values():
                shown.append(repr(value))
                attributes = getattr(value, "__dict__", None)
                if isinstance(attributes, dict):
                    shown.append(repr(attributes))
            trace = trace.tb_next
        pending.extend((current.__cause__, current.__context__))
    return "\n".join(shown)


class SendingTest(unittest.TestCase):
    def test_without_a_base_url_the_client_calls_the_base_url_of_the_specification(self) -> None:
        self.assertEqual(_contract.BASE_URL, "https://api.lexq.io")
        target = lexq.LexqClient(API_KEY)._target  # type: ignore[attr-defined]
        self.assertEqual((target.host, target.port, target.tls, target.prefix), ("api.lexq.io", 443, True, ""))

    def test_the_request_is_a_json_post_to_the_group_with_the_key_in_x_api_key(self) -> None:
        with FakeLexq(decision()) as fake:
            client_for(fake).execute("group-1", {"amount": 1}, fallback=no_fallback, idempotency_key="key-1")
        request = fake.received[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.path, "/api/v1/execution/groups/group-1")
        self.assertEqual(request.headers["x-api-key"], API_KEY)
        self.assertEqual(request.headers["content-type"], "application/json")
        self.assertEqual(request.headers["accept"], "application/json")
        self.assertEqual(request.headers["idempotency-key"], "key-1")
        self.assertNotIn("authorization", request.headers)
        self.assertEqual(request.body, b'{"facts":{"amount":1}}')

    def test_the_user_agent_is_the_repository_name_and_the_version_of_the_installed_package(self) -> None:
        with FakeLexq(decision()) as fake:
            client_for(fake).execute("g", {}, fallback=no_fallback)
        # The version that pip records for the package these tests import, which the build
        # takes from pyproject.toml.
        self.assertEqual(fake.received[0].headers["user-agent"], "lexq-sdk-python/" + importlib.metadata.version("lexq"))

    def test_the_group_id_is_encoded_into_one_path_segment(self) -> None:
        with FakeLexq(decision()) as fake:
            client_for(fake).execute("a b/c?d#e%f+g~\N{EURO SIGN}", {}, fallback=no_fallback)
        self.assertEqual(fake.received[0].path, "/api/v1/execution/groups/a%20b%2Fc%3Fd%23e%25f%2Bg~%E2%82%AC")

    def test_a_path_in_the_base_url_is_kept_in_front_of_the_api_path(self) -> None:
        with FakeLexq(decision()) as fake:
            client_for(fake.base_url + "/lexq/").execute("g", {}, fallback=no_fallback)
        self.assertEqual(fake.received[0].path, "/lexq/api/v1/execution/groups/g")

    def test_the_body_holds_only_facts_and_contexts_and_leaves_out_contexts_when_the_call_has_none(self) -> None:
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            client.execute("g", {"a": 1}, fallback=no_fallback)
            client.execute("g", {"a": 1}, contexts={"trafficKey": "k"}, fallback=no_fallback)
        self.assertEqual(fake.received[0].body, b'{"facts":{"a":1}}')
        self.assertEqual(fake.received[1].body, b'{"facts":{"a":1},"contexts":{"trafficKey":"k"}}')

    def test_null_is_sent_as_null_at_every_level_and_keeps_its_key(self) -> None:
        with FakeLexq(decision()) as fake:
            client_for(fake).execute("g", {"a": None, "b": [None, {"c": None}]}, contexts={"d": None}, fallback=no_fallback)
        self.assertEqual(fake.received[0].body, b'{"facts":{"a":null,"b":[null,{"c":null}]},"contexts":{"d":null}}')

    def test_traffic_key_stays_where_the_caller_put_it(self) -> None:
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            client.execute("g", {"trafficKey": "in-facts"}, fallback=no_fallback)
            client.execute("g", {}, contexts={"trafficKey": "in-contexts"}, fallback=no_fallback)
        self.assertEqual(json.loads(fake.received[0].body), {"facts": {"trafficKey": "in-facts"}})
        self.assertEqual(json.loads(fake.received[1].body), {"facts": {}, "contexts": {"trafficKey": "in-contexts"}})

    def test_an_unpaired_surrogate_in_a_property_name_goes_out_as_an_escape_and_lexq_refuses_it(self) -> None:
        with FakeLexq(error(400, "C-005", "Invalid data type.")) as fake:
            result = client_for(fake).execute("g", {"k\U0000d800": 1}, fallback=lambda e: e)
        self.assertEqual(fake.received[0].body, b'{"facts":{"k\\ud800":1}}')
        self.assertEqual(result.source, "fallback")
        assert isinstance(result, lexq.FallbackResult)
        self.assertEqual((result.error.reason, result.error.status, result.error.error_code), ("response", 400, "C-005"))

    def test_an_unpaired_surrogate_in_a_value_comes_back_as_it_was_sent(self) -> None:
        with FakeLexq(echo()) as fake:
            result = client_for(fake).execute("g", {"v": "a\U0000dc00b"}, fallback=no_fallback)
        assert isinstance(result, lexq.DecisionResult)
        self.assertEqual(result.input_facts, {"v": "a\U0000dc00b"})

    def test_a_group_id_that_a_url_cannot_carry_is_a_programming_error_and_sends_nothing(self) -> None:
        refused = {
            "": "group_id is empty",
            ".": 'group_id cannot be ".": in a URL it moves the request to another path',
            "..": 'group_id cannot be "..": in a URL it moves the request to another path',
            "a\U0000d800": "group_id holds a surrogate code point, which a URL cannot carry",
            "a\U0000d83d\U0000de00": "group_id holds a surrogate code point, which a URL cannot carry",
        }
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            for group_id, message in refused.items():
                with self.subTest(group_id=group_id), self.assertRaises(ValueError) as caught:
                    client.execute(group_id, {}, fallback=no_fallback)
                self.assertEqual(str(caught.exception), message)
            with self.assertRaises(TypeError):
                client.execute(None, {}, fallback=no_fallback)  # type: ignore[arg-type]
            # A dot that is not the whole ID stays in the path.
            client.execute("...", {}, fallback=no_fallback)
        self.assertEqual([r.path for r in fake.received], ["/api/v1/execution/groups/..."])

    def test_plain_http_is_accepted_only_for_localhost_127_0_0_1_and_the_ipv6_loopback(self) -> None:
        accepted = [
            "https://api.lexq.io",
            "https://API.LEXQ.IO:8443/prefix",
            "http://localhost",
            "http://LOCALHOST:8080",
            "http://127.0.0.1:1",
            "http://[::1]:8080/",
        ]
        for base_url in accepted:
            with self.subTest(base_url=base_url):
                lexq.LexqClient(API_KEY, base_url=base_url)
        refused = [
            "http://api.lexq.io",
            "http://127.0.0.2",
            "http://localhost.example.com",
            "ftp://api.lexq.io",
            "api.lexq.io",
            "https://",
            "https://user:secret@api.lexq.io",
            "https://api.lexq.io/?q=1",
            "https://api.lexq.io/?",
            "https://api.lexq.io/#top",
            "https://api.lexq.io:70000",
            "https://api.lexq.io:port",
            "https://api.lexq.io/a b",
            "https://[::1",
            "https://api.lexq.io/\N{EURO SIGN}",
            "https://api..lexq.io",
            "https://" + "a" * 64 + ".lexq.io",
            "",
        ]
        for base_url in refused:
            with self.subTest(base_url=base_url), self.assertRaises(ValueError):
                lexq.LexqClient(API_KEY, base_url=base_url)
        with self.assertRaises(ValueError) as caught:
            lexq.LexqClient(API_KEY, base_url="https://api..lexq.io")
        self.assertEqual(str(caught.exception), "base_url has a host name that is not a valid DNS name")
        for base_url in ("http://localhost:0", "https://api.lexq.io:65536"):
            with self.subTest(base_url=base_url), self.assertRaises(ValueError) as caught:
                lexq.LexqClient(API_KEY, base_url=base_url)
            self.assertEqual(str(caught.exception), "base_url must have a port from 1 to 65535")
        with self.assertRaises(TypeError):
            lexq.LexqClient(API_KEY, base_url=None)  # type: ignore[arg-type]

    def test_an_api_key_that_is_not_printable_ascii_without_spaces_raises(self) -> None:
        for api_key in ["", "a b", " key", "key\n", "k\N{EURO SIGN}y", "key\x00"]:
            with self.subTest(api_key=api_key), self.assertRaises(ValueError) as caught:
                lexq.LexqClient(api_key)
            self.assertEqual(str(caught.exception), "api_key must be a LexQ API key: printable ASCII with no spaces")
        with self.assertRaises(TypeError):
            lexq.LexqClient(None)  # type: ignore[arg-type]

    def test_the_api_key_never_reaches_an_error_or_the_clients_text(self) -> None:
        errors: list[lexq.LexqError] = []
        with FakeLexq(error(401, "A-003", "Invalid API Key"), error(503, "C-004")) as fake:
            client = client_for(fake, retries=False)
            client.execute("g", {}, fallback=errors.append)
            client.execute("g", {}, fallback=errors.append)
            client.execute("g", {"n": float("nan")}, fallback=errors.append)
        self.assertNotIn(API_KEY, repr(client))
        self.assertNotIn(API_KEY, str(client))
        for caught in errors:
            self.assertNotIn(API_KEY, str(caught))
            self.assertNotIn(API_KEY, repr(caught))
            self.assertNotIn(API_KEY, repr(caught.__dict__))
        with self.assertRaises(ValueError) as refused:
            lexq.LexqClient("a b secret")
        self.assertNotIn("secret", str(refused.exception))

    def test_http_client_debug_output_that_the_application_turned_on_does_not_print_the_api_key(self) -> None:
        printed = io.StringIO()
        with FakeLexq(decision()) as fake, mock.patch.object(http.client.HTTPConnection, "debuglevel", 1):
            with contextlib.redirect_stdout(printed):
                result = client_for(fake).execute("g", {"a": 1}, fallback=no_fallback)
        self.assertEqual(result.source, "lexq")
        self.assertNotIn(API_KEY, printed.getvalue())

    def test_an_error_the_constructor_raises_keeps_no_frame_that_holds_the_key_or_the_base_url(self) -> None:
        # Each call is a lambda over module constants, so that no frame of the test holds them.
        # The last three base URLs fail where the client raises its own error from None, which
        # leaves the first error as the context.
        def with_password(rest: str) -> str:
            return "https://user:" + SECRET_PASSWORD + rest

        calls: dict[str, Any] = {
            "a key with a line break": lambda: lexq.LexqClient(SECRET_KEY + "\n"),
            "plain http to another host": lambda: lexq.LexqClient(SECRET_KEY, base_url="http://api.lexq.io"),
            "a deadline of 0": lambda: lexq.LexqClient(SECRET_KEY, deadline=0),
            "a breaker threshold of 0": lambda: lexq.LexqClient(SECRET_KEY, breaker_threshold=0),
            "credentials in the base URL": lambda: lexq.LexqClient(SECRET_KEY, base_url=with_password("@api.lexq.io")),
            "an IPv6 address left open": lambda: lexq.LexqClient(SECRET_KEY, base_url=with_password("@[::1")),
            "a host name with an empty label": lambda: lexq.LexqClient(SECRET_KEY, base_url=with_password("@api..lexq.io")),
            "a port that is not a number": lambda: lexq.LexqClient(SECRET_KEY, base_url=with_password("@api.lexq.io:x")),
        }
        for name, construct in calls.items():
            with self.subTest(name):
                try:
                    construct()
                except (TypeError, ValueError) as raised:
                    kept = reachable(raised)
                else:
                    self.fail("the constructor raised nothing")
                self.assertIn("LexqClient", kept)
                self.assertNotIn(SECRET_KEY, kept)
                self.assertNotIn(SECRET_PASSWORD, kept)
        with mock.patch.object(sys, "platform", "ios"):
            try:
                lexq.LexqClient(SECRET_KEY)
            except RuntimeError as raised:
                kept = reachable(raised)
            else:
                self.fail("the constructor raised nothing")
        self.assertNotIn(SECRET_KEY, kept)

    def test_tls_session_secrets_are_not_written_where_sslkeylogfile_says(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"SSLKEYLOGFILE": os.path.join(folder, "keys")}):
            context = lexq.LexqClient(API_KEY)._context  # type: ignore[attr-defined]
        self.assertIsNone(context.keylog_filename)

    def test_over_https_the_client_checks_the_certificate_and_the_host_name(self) -> None:
        # Records how the client wraps its socket in TLS, then ends the attempt there. Nothing
        # needs to accept the connection: the system completes it for a listening socket.
        seen: list[tuple[Any, ...]] = []

        def record(context: ssl.SSLContext, sock: Any, *args: Any, server_hostname: Any = None, **kwargs: Any) -> Any:
            seen.append((context.verify_mode, context.check_hostname, server_hostname))
            raise ssl.SSLError("stopped by the test")

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            with mock.patch.object(ssl.SSLContext, "wrap_socket", record):
                result = client_for(f"https://127.0.0.1:{port}", retries=False).execute("g", {}, fallback=lambda e: e)
        finally:
            listener.close()
        self.assertEqual(seen, [(ssl.CERT_REQUIRED, True, "127.0.0.1")])
        self.assertEqual((result.error.reason, str(result.error)), ("connection", "Could not reach LexQ: ssl.SSLError"))

    def test_an_error_never_carries_a_fact_value(self) -> None:
        errors: list[lexq.LexqError] = []
        facts: dict[str, Any] = {"card": "4111-secret", "amount": float("nan")}
        with FakeLexq(error(400, "P-015", "Required fact is missing.")) as fake:
            client = client_for(fake)
            client.execute("g", facts, fallback=errors.append)
            client.execute("g", {"card": "4111-secret"}, fallback=errors.append)
        self.assertEqual(str(errors[0]), "facts.amount is NaN, which JSON cannot carry")
        for caught in errors:
            self.assertNotIn("4111-secret", str(caught))
            self.assertNotIn("4111-secret", repr(caught.__dict__))

    def test_an_error_never_carries_a_raw_reply(self) -> None:
        def not_http(conn: Any) -> None:
            conn.sendall(b"secret-banner\r\nINFO forged line\r\n\r\n")

        html = raw_server(lambda conn: conn.sendall(
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 29\r\n\r\n<html>secret-page body</html>"
        ))
        errors: list[lexq.LexqError] = []
        client_for(raw_server(not_http), retries=False).execute("g", {}, fallback=errors.append)
        client_for(html, retries=False).execute("g", {}, fallback=errors.append)
        self.assertEqual([e.reason for e in errors], ["connection", "response"])
        self.assertEqual(str(errors[0]), "Could not reach LexQ: http.client.BadStatusLine")
        self.assertEqual(str(errors[1]), "LexQ answered 503 with a body that is not JSON")
        for caught in errors:
            self.assertIsNone(caught.__cause__)
            self.assertNotIn("secret", repr(caught.__dict__))

    def test_the_client_refuses_to_start_where_the_api_key_would_reach_every_user(self) -> None:
        for platform in ("emscripten", "ios", "tvos", "visionos", "watchos", "android"):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                with self.assertRaises(RuntimeError) as caught:
                    lexq.LexqClient(API_KEY)
                self.assertTrue(str(caught.exception).startswith("LexqClient runs on a server only: "))
        for platform in ("linux", "darwin", "win32", "cygwin", "freebsd14"):
            # Over http, so that no TLS context reads the certificates of a system that is not here.
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                lexq.LexqClient(API_KEY, base_url="http://localhost")


if __name__ == "__main__":
    unittest.main()
