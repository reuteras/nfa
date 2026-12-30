"""Unit tests for nfa (no Arkime server needed)."""

import asyncio
import contextlib
import json
import logging
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests
from fastapi import HTTPException

CONFIG = """[api]
username = user
password = secret
url = http://arkime.example:8009
domain = .nodes.example
port = 8005
proto = https://
tempdir = tmp
"""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# main reads config.ini and mounts static/ from the current directory on import.
# Import it in an empty directory, so a real config.ini is never used.
with tempfile.TemporaryDirectory() as _tmp, contextlib.chdir(_tmp), mock.patch.dict(os.environ):
    for _name in [n for n in os.environ if n.upper().startswith("API_")]:
        del os.environ[_name]
    Path("config.ini").write_text(CONFIG, encoding="utf-8")
    Path("static").mkdir()
    import main as nfa


def setUpModule():
    """Keep the expected errors out of the test output."""
    logging.disable(logging.CRITICAL)
    unittest.addModuleCleanup(logging.disable, logging.NOTSET)


def reply(content=b"", status=200):
    """Build the parts of a requests response that nfa uses."""
    return SimpleNamespace(status_code=status, content=content, headers={})


def pcap():
    """Build a capture file with one DNS query from 10.0.0.1 to 10.0.0.2."""
    dns = struct.pack(">6H", 1, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00" + struct.pack(">2H", 1, 1)
    udp = struct.pack(">4H", 40000, 53, 8 + len(dns), 0) + dns
    ip = struct.pack(">2B3H2BH4s4s", 0x45, 0, 20 + len(udp), 1, 0, 64, 17, 0, bytes([10, 0, 0, 1]), bytes([10, 0, 0, 2]))
    frame = b"\x02" * 6 + b"\x04" * 6 + b"\x08\x00" + ip + udp
    header = struct.pack("<I2H4I", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    return header + struct.pack("<4I", 1767225600, 0, len(frame), len(frame)) + frame


class NfaTestCase(unittest.TestCase):
    """Replaces requests.get, and saves files in a temporary directory."""

    def setUp(self):
        """Set up the fake server."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.set(api_tempdir=self.dir)
        patcher = mock.patch.object(nfa.requests, "get")
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def set(self, **values):
        """Change settings for this test."""
        for name, value in values.items():
            patcher = mock.patch.object(nfa.settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def requested(self):
        """Return (url without query, expression) for each request."""
        urls = [urlsplit(call.args[0]) for call in self.get.call_args_list]
        return [(f"{u.scheme}://{u.netloc}{u.path}", parse_qs(u.query)["expression"][0]) for u in urls]

    def assert_http_error(self, status, function, *args):
        """Check that the call raises HTTPException with this status."""
        with self.assertRaises(HTTPException) as caught:
            function(*args)
        self.assertEqual(caught.exception.status_code, status)


class TestHelpers(NfaTestCase):
    """Functions without requests."""

    def test_settings_from_config(self):
        """Values come from config.ini; missing ones get a default."""
        self.assertEqual(nfa.settings.api_username, "user")
        self.assertEqual(nfa.settings.api_port, "8005")
        self.assertEqual(nfa.settings.api_pcap_url, "")
        self.assertTrue(nfa.settings.api_multi)

    def test_date_to_timestamp(self):
        """Dates with a time zone are converted; others are refused."""
        self.assertEqual(nfa.date_to_timestamp("1970-01-01T00:00:00.000Z"), "0")
        self.assertEqual(nfa.date_to_timestamp("2026-01-01T01:00:00+01:00"), "1767225600")
        self.assert_http_error(400, nfa.date_to_timestamp, "not a date")

    def test_clean_root_id(self):
        """The prefix before : or @ is removed."""
        for value, expected in {"260101-abc": "260101-abc", "node:260101-abc": "260101-abc", "3@abc": "abc"}.items():
            with self.subTest(value=value):
                self.assertEqual(nfa.clean_root_id(value), expected)

    def test_node_url(self):
        """Only host name characters are allowed in a node name."""
        self.assertEqual(nfa._node_url("node-1"), "https://node-1.nodes.example:8005")
        for node in ("", "evil.example/", "a@evil.example", "a:80", "a?b", "a#", "a\n"):
            with self.subTest(node=node):
                self.assert_http_error(400, nfa._node_url, node)

    def test_single_url(self):
        """The port is added only if the url has none."""
        self.assertEqual(nfa._single_url(), "http://arkime.example:8009")
        self.set(api_url="http://arkime.example")
        self.assertEqual(nfa._single_url(), "http://arkime.example:8005")

    def test_log_format(self):
        """Log records are one line of JSON."""
        record = logging.LogRecord("nfa", logging.INFO, "f", 1, "a\n%s", ("b",), None)
        line = nfa._JsonFormatter().format(record)
        self.assertNotIn("\n", line)
        self.assertEqual(json.loads(line)["message"], "a\nb")

    def test_index_page(self):
        """The index page is pretty printed JSON."""
        body = asyncio.run(nfa.root()).body
        self.assertIn("message", json.loads(body))
        self.assertIn(b"\n    ", body)


class TestQueryArkime(NfaTestCase):
    """The rootId lookup."""

    def test_query(self):
        """The expression is quoted, and credentials are sent in multi mode."""
        self.get.return_value = reply(b"root\n")
        self.assertEqual(nfa.get_rootid_from_sessionid("1", "2", "a&b"), "root")
        self.assertEqual(self.requested(), [("http://arkime.example:8009/unique.txt", "id == a&b")])
        query = parse_qs(urlsplit(self.get.call_args.args[0]).query)
        self.assertEqual((query["startTime"], query["stopTime"], query["exp"]), (["1"], ["2"], ["rootId"]))
        auth = self.get.call_args.kwargs["auth"]
        self.assertEqual((auth.username, auth.password), ("user", "secret"))

    def test_no_credentials_without_multi(self):
        """Credentials are only used in multi mode."""
        self.set(api_multi=False)
        self.get.return_value = reply(b"root")
        nfa.query_arkime("1", "2", "q", "f")
        self.assertNotIn("auth", self.get.call_args.kwargs)

    def test_session_without_rootid(self):
        """The session id is used when Arkime has no rootId."""
        self.get.return_value = reply(b"\n")
        self.assertEqual(nfa.get_rootid_from_sessionid("1", "2", "abc"), "abc")

    def test_errors(self):
        """Connection errors and HTTP errors have their own status."""
        self.get.side_effect = requests.ConnectionError
        self.assert_http_error(503, nfa.query_arkime, "1", "2", "q", "f")
        self.get.side_effect = [reply(b"denied", 401)]
        self.assert_http_error(404, nfa.query_arkime, "1", "2", "q", "f")


class TestRetrievePcap(NfaTestCase):
    """The PCAP download."""

    def retrieve(self, session_id="ses"):
        """Fetch a capture file for rootId root."""
        return nfa.retrive_pcap_from_sessionid(("1", "2"), "node", "root", session_id)

    def test_saved_in_tempdir(self):
        """The data is saved in a new file in tempdir."""
        self.get.return_value = reply(b"data")
        first, second = self.retrieve(), self.retrieve()
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, Path(self.dir))
        self.assertEqual(first.read_bytes(), b"data")

    def test_server(self):
        """pcap_url goes before the node, and the node before url."""
        self.get.return_value = reply(b"data")
        self.retrieve()
        self.set(api_multi=False)
        self.retrieve()
        self.set(api_pcap_url="https://proxy.example/arkime")
        self.retrieve()
        self.assertEqual(
            [url for url, _ in self.requested()],
            [
                "https://node.nodes.example:8005/sessions.pcap",
                "http://arkime.example:8009/sessions.pcap",
                "https://proxy.example/arkime/sessions.pcap",
            ],
        )

    def test_falls_back_to_session_id(self):
        """The session id is tried when rootId gives an error or no data."""
        for bad in (reply(), reply(b"error", 500)):
            with self.subTest(status=bad.status_code):
                self.get.reset_mock()
                self.get.side_effect = [bad, reply(b"data")]
                self.assertEqual(self.retrieve().read_bytes(), b"data")
                self.assertEqual([query for _, query in self.requested()], ["rootId == root", "id == ses"])

    def test_errors(self):
        """No data and connection errors give 503, and leave no file."""
        self.get.return_value = reply()
        self.assert_http_error(503, self.retrieve)
        self.assert_http_error(503, self.retrieve, None)
        self.get.side_effect = requests.Timeout
        self.assert_http_error(503, self.retrieve)
        self.assertEqual(os.listdir(self.dir), [])


class TestNfstream(NfaTestCase):
    """Requests from start to end, with the real nfstream."""

    def serve(self, data):
        """Answer the rootId lookup with nothing and the download with data."""
        self.get.side_effect = lambda url, **_: reply(data if "/sessions.pcap" in url else b"")

    def test_flow(self):
        """The flow in the capture file is returned as JSON."""
        self.serve(pcap())
        flow = nfa.get_rootid("node:abc", node="node")
        self.assertEqual((flow["src_ip"], flow["dst_ip"], flow["dst_port"]), ("10.0.0.1", "10.0.0.2", 53))
        self.assertEqual(flow["application_name"].split(".")[0], "DNS")
        self.assertEqual(flow["bidirectional_packets"], 1)
        self.assertEqual({query for _, query in self.requested()}, {"id == abc", "rootId == abc"})
        self.assertEqual(json.loads(nfa.get_visual_rootid("abc", node="node").body)["dst_port"], 53)
        self.assertEqual(os.listdir(self.dir), [])

    def test_broken_capture_file(self):
        """A file nfstream can't read gives 404, and is removed."""
        self.serve(b"not a capture file")
        self.assert_http_error(404, nfa.get_rootid, "abc")
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
