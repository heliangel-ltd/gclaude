"""gaents.py against odd answers: a call that was delivered never fails on its price, and a call that was not raises GaentsError."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import gaents  # noqa: E402

OK = json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode()


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        env = mock.patch.dict(os.environ, {"GAENTS_API_KEY": "not-a-real-key"})
        env.start()
        self.addCleanup(env.stop)

    def chat(self, *answers, **settings):
        """chat() with _http giving these answers in turn (a triple, or an exception to raise)."""
        s = gaents.load_settings(overrides={"retry_after_default_s": 0, "call_log": str(self.d / "log.jsonl"), **settings})
        with mock.patch.object(gaents, "_http", side_effect=list(answers)), mock.patch.object(gaents.time, "sleep") as self.sleep:
            return gaents.chat("m", [], settings=s)

    def test_price_header_that_is_not_a_number(self):
        for price, want in (("0.5", 0.5), ("free", None), ("nan", None), ("inf", None), ("", None)):
            with self.subTest(price=price):
                r = self.chat((200, {"X-Price-Charged-Usd": price}, OK))
                self.assertEqual((r.text, r.price_usd), ("hi", want))

    def test_provider_cost_that_is_not_a_number(self):
        for cost, want in ((0.25, (0.25, "proof")), ("n/a", (None, "proof_unreadable")), ({}, (None, "proof_unreadable"))):
            with self.subTest(cost=cost):
                proof = json.dumps({"proof": {"provider_cost_usd": cost}}).encode()
                r = self.chat((200, {"X-Proof": "ab"}, OK), (200, {}, proof), provider_cost_from_proof=True)
                self.assertEqual((r.provider_cost_usd, r.provider_cost_source), want)

    def test_odd_retry_after_waits_the_default(self):
        for ra, want in (("\u00b2", 0.0), ("1.2.3", 0.0), ("9" * 400, 0.0), ("-1", 0.0), ("0.5", 0.5)):
            with self.subTest(retry_after=ra[:5]):
                self.assertEqual(self.chat((503, {"Retry-After": ra}, b"{}"), (200, {}, OK)).text, "hi")
                self.sleep.assert_called_once_with(want)

    def test_network_error_is_a_gaents_error_and_is_logged(self):
        for exc in (urllib.error.URLError("refused"), TimeoutError("timed out")):
            with self.subTest(exc=type(exc).__name__), self.assertRaises(gaents.GaentsError) as c:
                self.chat(exc)
            self.assertEqual((c.exception.status, c.exception.code), (0, type(exc).__name__))
            row = json.loads((self.d / "log.jsonl").read_text().splitlines()[-1])
            self.assertEqual((row["status"], row["error"]), (0, type(exc).__name__))

    def test_odd_keepalive_envelopes_are_a_502(self):
        h = {"Content-Type": "text/event-stream"}
        for data in ("[1]", "null", "5", '{"status": "x"}', '{"status": 200, "headers": [1]}', "{"):
            with self.subTest(data=data):
                st, _, raw = gaents._unwrap_keepalive(200, h, gaents.KEEPALIVE_EVENT + data.encode() + b"\n\n")
                self.assertEqual((st, json.loads(raw)["error"]["code"]), (502, "bad_keepalive_answer"))

    def test_account_settings_mistakes_are_no_key(self):
        bad = self.d / "keys.env"
        bad.write_bytes(b"K=\xff\xfe\n")
        for agent in ({"key_env": "NOT_SET_ANYWHERE", "env_file": str(bad)}, {"env_file": str(bad)}):
            with self.subTest(agent=sorted(agent)), self.assertRaises(gaents.GaentsError) as c:
                gaents.credentials("a", {"agents": {"a": agent}})
            self.assertEqual(c.exception.code, "no_key")

    def test_p90_is_the_nearest_rank(self):
        for n, want in ((1, 1), (9, 9), (10, 9), (11, 10), (20, 18), (100, 90)):
            with self.subTest(n=n):
                rows = [{"status": 200, "model": "m", "latency_ms": i + 1} for i in range(n)]
                self.assertEqual(gaents.summarise(rows)[0]["p90_latency_ms"], want)


if __name__ == "__main__":
    unittest.main()
