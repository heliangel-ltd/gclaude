"""The README says gclaude sends nothing home. This test pins the code to that claim: the only network code is
gaents._http, and it is called only for the endpoint the user configured (chat, proof lookup, model list)."""
import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
NET_MODULES = {"urllib", "urllib.request", "urllib.error", "http", "http.client", "socket", "ssl", "requests",
               "httpx", "aiohttp", "smtplib", "ftplib", "telnetlib", "xmlrpc", "xmlrpc.client"}


def imports(path):
    tree = ast.parse(path.read_text())
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


class NoPhoneHome(unittest.TestCase):
    def test_gclaude_imports_no_network_module(self):
        self.assertEqual(imports(ROOT / "gclaude") & NET_MODULES, set())

    def test_gaents_network_modules_are_urllib_only(self):
        self.assertEqual(imports(ROOT / "gaents.py") & NET_MODULES, {"urllib.error", "urllib.request"})

    def test_one_open_inside_http(self):
        src = (ROOT / "gaents.py").read_text()
        self.assertEqual((src.count("_OPENER.open("), src.count("urlopen("), src.count("build_opener(")), (1, 0, 1))
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_http")
        self.assertIn("_OPENER.open(", ast.get_source_segment(src, fn))

    def test_http_calls_only_the_configured_endpoint(self):
        src = (ROOT / "gaents.py").read_text()
        calls = re.findall(r'_http\("(GET|POST)", (.+?), (?:None|body),', src)
        self.assertEqual(sorted(calls), sorted([
            ("POST", "url"),                                        # <base>/v1/chat/completions (chat)
            ("GET", 'f"{base}/v1/proofs/{proof_hex}"'),             # provider_cost_from_proof: true only
            ("GET", 'base_url(agent, s) + "/v1/models"'),           # `python3 gaents.py models` only
            ("GET", 'base_url(agent, s) + "/v1/proofs/" + proof_hex'),  # `python3 gaents.py proof <hex>` only
        ]))
        self.assertIn('url = base + path', src)
        self.assertEqual(re.findall(r'_paid_post\("([^"]+)"', src), ["/v1/chat/completions"])


if __name__ == "__main__":
    unittest.main()
