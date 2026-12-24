"""A redirect must never carry the API key (or the prompt) to another address: two loopback servers, one redirecting to the other."""
import http.server
import os
import pathlib
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import gaents  # noqa: E402


class _Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass


class RedirectTest(unittest.TestCase):
    def setUp(self):
        seen = self.seen = []

        class Target(_Quiet):
            def answer(self):
                seen.append((self.command, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_GET = do_POST = answer
        self.target = self.serve(Target)
        test = self

        class Origin(_Quiet):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(test.code)
                self.send_header("Location", test.location)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST = answer
        self.origin = self.serve(Origin)

    def serve(self, handler):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_no_redirect_is_followed(self):
        for self.code in (301, 302, 303, 307, 308):
            for self.location in (f"http://localhost:{self.target}/x", f"http://127.0.0.1:{self.origin}/loop"):
                for method, body in (("POST", {"x": 1}), ("GET", None)):
                    with self.subTest(code=self.code, location=self.location, method=method):
                        st, _, raw = gaents._http(method, f"http://127.0.0.1:{self.origin}/v1/chat/completions", body,
                                                  {"Authorization": "Bearer not-a-real-key"}, 5)
                        self.assertEqual(st, self.code)
                        self.assertIn(b"redirect_refused", raw)
        self.assertEqual(self.seen, [])

    def test_chat_raises_a_readable_error(self):
        self.code, self.location = 302, f"http://localhost:{self.target}/x"
        old = {k: os.environ.get(k) for k in ("GAENTS_BASE_URL", "GAENTS_API_KEY")}
        os.environ.update(GAENTS_BASE_URL=f"http://127.0.0.1:{self.origin}", GAENTS_API_KEY="not-a-real-key")
        try:
            with self.assertRaises(gaents.GaentsError) as cm:
                gaents.chat("m", [{"role": "user", "content": "hi"}], settings={**gaents.load_settings(), "call_log": None})
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.update({k: v})
        self.assertEqual((cm.exception.status, cm.exception.code), (302, "redirect_refused"))
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
