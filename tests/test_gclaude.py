"""Tests for gclaude: a fake `claude` binary + a fake gaents server, gclaude run as a subprocess (as callers run it)."""
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
GCLAUDE = str(HERE / "gclaude")

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_LOG"]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin}) + "\n")
mode = os.environ.get("FAKE_MODE", "ok")
fmt = sys.argv[sys.argv.index("--output-format") + 1] if "--output-format" in sys.argv else "text"
if mode == "ok":
    env = {"type": "result", "subtype": "success", "is_error": False, "api_error_status": None, "result": "sub-answer",
           "session_id": "s-1", "total_cost_usd": 0.0123, "usage": {"input_tokens": 5, "output_tokens": 2,
           "cache_read_input_tokens": 7, "cache_creation_input_tokens": 0}, "modelUsage": {"claude-haiku-5-5": {"outputTokens": 2}}}
    env.update(json.loads(os.environ.get("FAKE_ENV") or "{}"))
    print(json.dumps(env) if fmt == "json" else "sub-answer:" + stdin.strip())
    sys.exit(0)
if mode == "quota":
    msg, st = "You've hit your session limit · resets 8pm (UTC)", 429
elif mode == "auth":
    msg, st = "Failed to authenticate. API Error: 401", 401
else:
    msg, st = "some other failure", 500
if fmt == "json":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": st, "result": msg,
                      "session_id": "s-2", "total_cost_usd": 0, "usage": {}}))
else:
    print(msg)
sys.exit(1)
'''


FAKE_CLI = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
stdin = sys.stdin.read()
pf = args[args.index("--prompt-file") + 1] if "--prompt-file" in args else None
prompt = open(pf).read() if pf else (args[args.index("-p") + 1] if "-p" in args and args[args.index("-p") + 1] else stdin)
with open(os.environ["FAKE_CLI_LOG"], "a") as f:
    f.write(json.dumps({"tool": os.path.basename(sys.argv[0]), "argv": args, "stdin": stdin, "prompt": prompt}) + "\n")
mode = os.environ.get("FAKE_CLI_MODE_" + os.path.basename(sys.argv[0]).upper(), "ok")
ans = os.environ.get("FAKE_CLI_ANS_" + os.path.basename(sys.argv[0]).upper(), "cli-answer")
if mode == "auth":
    print("Please visit the following URL to authorize the application: https://x")
    sys.exit(0)
if mode == "garbage":
    print("not json at all")
    sys.exit(0)
if "-o" in args and "{out}" not in args and args[args.index("-o") + 1] != "json":
    open(args[args.index("-o") + 1], "w").write(ans)
    sys.exit(0)
print(json.dumps({"response": ans, "stats": {}}))
"""


class FakeGaents(http.server.BaseHTTPRequestHandler):
    calls = []
    mode = "ok"
    answer = "gaents-answer"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeGaents.calls.append({"path": self.path, "body": body, "headers": dict(self.headers.items())})
        if FakeGaents.mode == "err":
            out, st, hdr = {"error": {"code": "bad_request", "message": "nope"}}, 400, {}
        elif FakeGaents.mode == "gatecap":
            out, st, hdr = {"error": {"code": "account_cap", "message": "account at its daily cap", "cap_usd": 5.0,
                                      "spent_usd": 5.0012, "window": "day"}}, 429, {}
        elif FakeGaents.mode == "nocash":
            out, st, hdr = {"error": {"code": "no_cash", "message": "no no-cash route can serve"}, "charged": False}, 503, {}
        elif FakeGaents.mode == "broke":
            out, st, hdr = {"error": {"code": "insufficient_balance", "message": "acct has 0 usd_micro, needs 500"}}, 402, {}
        else:
            out = {"id": "x", "model": "anthropic/claude-haiku-5.5", "choices": [{"message": {"role": "assistant",
                   "content": FakeGaents.answer}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 11, "completion_tokens": 3}}
            if FakeGaents.mode == "effort_not_applied":      # the gate's reply shape when effort was not applied
                out["gaents"] = {"effort_not_applied": {"requested": body.get("reasoning_effort"), "open": ["low", "medium"],
                                                        "escalated_only": ["high", "xhigh", "max"], "may_escalate": False}}
            st, hdr = 200, {"X-Proof": "ab" * 32, "X-Price-Charged-Usd": "0.000500", "X-Model-Reported": "anthropic/claude-haiku-5.5",
                            "X-Gaents-Served-Family": "claude-haiku", "X-Quote-Id": "q1", "X-Gaents-Cached-Tokens": "9",
                            "X-Gaents-Cache-Discount-Usd": "0.000004"}
        raw = json.dumps(out).encode()
        self.send_response(st)
        for k, v in {"Content-Type": "application/json", "Content-Length": str(len(raw)), **hdr}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)


class GclaudeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGaents)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        FakeGaents.calls, FakeGaents.mode, FakeGaents.answer = [], "ok", "gaents-answer"
        fc = self.d / "claude"
        fc.write_text(FAKE_CLAUDE)
        fc.chmod(0o755)
        self.fake_log = self.d / "fake.jsonl"
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        gs = {"retry_503_max": 0, "retry_after_default_s": 0, "retry_after_cap_s": 1, "timeout_s": 10,
              "call_log": str(self.d / "calls.jsonl"), "provider_cost_from_proof": False}
        (self.d / "gaents.json").write_text(json.dumps(gs))
        self.settings = {"default": {"route": "subscription"}, "sites": {},
                         "model_map": {"haiku": "gaents/claude-haiku", "_default": None}, "gaents_agent": "t",
                         "gaents_settings_file": str(self.d / "gaents.json"), "real_claude": str(fc),
                         "meter_log": str(self.d / "meter.jsonl"), "state_file": str(self.d / "state.json"),
                         "limit_memo_seconds": None, "stop_files": [str(self.d / "ALL.STOP")],
                         "refusal": {"statuses": [402, 503], "codes": ["insufficient_balance"]}}

    def run_g(self, args, site="s", stdin=None, mode="ok", sites=None, env_extra=None, **extra):
        st = {**self.settings, **extra}
        st["sites"] = sites or {}
        (self.d / "g.json").write_text(json.dumps(st))
        env = {**os.environ, "GCLAUDE_SETTINGS": str(self.d / "g.json"), "FAKE_LOG": str(self.fake_log), "FAKE_MODE": mode,
               "GCLAUDE_CALL_SITE": site, "GAENTS_BASE_URL": self.base, "GAENTS_API_KEY": "test-key-not-real",
}
        for k in ("GCLAUDE_REAL_CLAUDE", "GAENTS_SETTINGS"):
            env.pop(k, None)
        env.update(env_extra or {})
        r = subprocess.run([sys.executable, GCLAUDE] + args, input=stdin if stdin is not None else "", capture_output=True,
                           text=True, env=env, timeout=60)
        return r

    def meter(self):
        return [json.loads(l) for l in (self.d / "meter.jsonl").read_text().splitlines()]

    def fake_calls(self):
        return [json.loads(l) for l in self.fake_log.read_text().splitlines()] if self.fake_log.exists() else []

    LEAN = ["-p", "--model", "haiku", "--output-format", "json", "--tools", "", "--strict-mcp-config", "--mcp-config",
            '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence"]

    # ------------------------------------------------------------------ subscription
    def test_subscription_json_passes_through_unchanged(self):
        r = self.run_g(self.LEAN + ["hello"], stdin="IN")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        fc = self.fake_calls()
        self.assertEqual(fc[0]["argv"], self.LEAN + ["hello"])
        self.assertEqual(fc[0]["stdin"], "IN")
        m = self.meter()[0]
        self.assertEqual((m["route_taken"], m["cost_usd"], m["cost_basis"]), ("subscription", 0.0123, "subscription_list_equivalent_usd"))
        self.assertEqual(m["model_reported"], "claude-haiku-5-5")
        self.assertEqual(FakeGaents.calls, [])

    # ------------------------------------------------------------------ main model (a WebSearch helper model can out-emit the main one)
    def _sub_with(self, args, fake_env):
        os.environ["FAKE_ENV"] = json.dumps(fake_env)
        try:
            r = self.run_g(args + ["--tools", "WebSearch", "-p", "--output-format", "json", "q"])
        finally:
            os.environ.pop("FAKE_ENV", None)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.meter()[-1]

    def test_main_model_asked_opus_beats_websearch_helper_haiku(self):
        m = self._sub_with(["--model", "opus"], {
            "usage": {"input_tokens": 900, "output_tokens": 40},
            "modelUsage": {"claude-haiku-5-5": {"inputTokens": 5000, "outputTokens": 800},
                           "claude-opus-5-5[1m]": {"inputTokens": 900, "outputTokens": 40}}})
        self.assertEqual((m["model_reported"], m["model_reported_basis"]), ("claude-opus-5-5[1m]", "asked"))

    def test_main_model_no_model_flag_usage_matches_sonnet(self):
        m = self._sub_with([], {
            "usage": {"input_tokens": 300, "output_tokens": 25},
            "modelUsage": {"claude-haiku-5-5": {"inputTokens": 4000, "outputTokens": 600},
                           "claude-sonnet-5-5": {"inputTokens": 300, "outputTokens": 25}}})
        self.assertEqual((m["model_reported"], m["model_reported_basis"]), ("claude-sonnet-5-5", "usage_match"))

    def test_main_model_ambiguous_falls_back_to_most_output(self):
        m = self._sub_with(["--model", "sonnet"], {
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "modelUsage": {"claude-haiku-5-5": {"inputTokens": 4000, "outputTokens": 600},
                           "claude-opus-5-5": {"inputTokens": 300, "outputTokens": 25}}})
        self.assertEqual((m["model_reported"], m["model_reported_basis"]), ("claude-haiku-5-5", "most_output"))

    def test_subscription_text_and_stdin_inherited(self):
        r = self.run_g(["-p", "--tools", "", "x"], stdin="piped")
        self.assertEqual(r.stdout.strip(), "sub-answer:piped")
        self.assertEqual(self.meter()[0]["rc"], 0)

    def test_call_site_flag_is_stripped(self):
        env_site = None
        r = self.run_g(self.LEAN + ["--call-site", "mine:1", "q"], site=env_site or "")
        self.assertNotIn("--call-site", self.fake_calls()[0]["argv"])
        self.assertEqual(self.meter()[0]["call_site"], "mine:1")
        self.assertEqual(r.returncode, 0)

    # ------------------------------------------------------------------ gaents route
    def test_gaents_same_json_envelope(self):
        sp = self.d / "sys.txt"
        sp.write_text("SYSTEM TEXT")
        FakeGaents.answer = '{"a": 2}'
        args = self.LEAN + ["--system-prompt-file", str(sp), "--json-schema", '{"type":"object"}', "--effort", "low", "PROMPT"]
        r = self.run_g(args, stdin="STDIN", sites={"s": {"route": "gaents:same", "failover": "same-family"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        for k in ("type", "subtype", "is_error", "result", "session_id", "total_cost_usd", "usage", "modelUsage", "stop_reason"):
            self.assertIn(k, env)
        self.assertEqual(env["structured_output"], {"a": 2})
        self.assertEqual(env["total_cost_usd"], 0.0005)
        # OpenAI's prompt_tokens (11) includes the 9 cached ones; Claude's input_tokens does not
        self.assertEqual((env["usage"]["input_tokens"], env["usage"]["cache_read_input_tokens"]), (2, 9))
        self.assertEqual(env["stop_reason"], "end_turn")
        self.assertEqual(env["gaents"]["proof"], "ab" * 32)
        self.assertEqual(env["gaents"]["served_family"], "claude-haiku")
        # usage equals the single modelUsage entry, so callers' answering_model() resolves the model
        mu = env["modelUsage"]["anthropic/claude-haiku-5.5"]
        self.assertEqual((mu["inputTokens"], mu["outputTokens"]), (2, 3))
        c = FakeGaents.calls[0]
        self.assertEqual(c["body"]["model"], "gaents/claude-haiku")
        self.assertEqual(c["headers"].get("X-Gaents-Failover"), "same-family")
        msgs = c["body"]["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertTrue(msgs[0]["content"].startswith("SYSTEM TEXT"))
        self.assertIn('{"type":"object"}', msgs[0]["content"])
        self.assertEqual(msgs[1]["content"], "PROMPT\n\nSTDIN")
        self.assertEqual(self.fake_calls(), [])                       # the real claude never ran
        m = self.meter()[0]
        self.assertEqual((m["route_taken"], m["alias"], m["cost_basis"], m["proof"]),
                         ("gaents", "gaents/claude-haiku", "gaents_account_usd", "ab" * 32))
        g = [json.loads(l) for l in (self.d / "calls.jsonl").read_text().splitlines()]
        self.assertEqual((g[0]["module"], g[0]["status"]), ("s", 200))  # the gaents client's own row, module = call site

    def test_gaents_text_output(self):
        r = self.run_g(["-p", "--model", "haiku", "--tools", "", "q"], sites={"s": {"route": "gaents:gaents/glm-flash"}})
        self.assertEqual(r.stdout, "gaents-answer\n")
        self.assertEqual(FakeGaents.calls[0]["body"]["model"], "gaents/glm-flash")
        self.assertNotIn("X-Gaents-Failover", FakeGaents.calls[0]["headers"])

    def test_schema_unparseable_is_error(self):
        FakeGaents.answer = "not json"
        r = self.run_g(self.LEAN + ["--json-schema", "{}", "q"], sites={"s": {"route": "gaents:same"}})
        env = json.loads(r.stdout)
        self.assertTrue(env["is_error"])
        self.assertEqual(env["subtype"], "error_max_structured_output_retries")
        self.assertEqual(r.returncode, 1)

    def test_gaents_error_envelope(self):
        FakeGaents.mode = "err"
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        env = json.loads(r.stdout)
        self.assertTrue(env["is_error"])
        self.assertEqual(env["api_error_status"], 400)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.meter()[0]["error"]["code"], "bad_request")

    def test_gaents_cap_reached_goes_to_subscription(self):
        sites = {"s": {"route": "gaents:same", "daily_cash_cap_usd": 0.0004}}
        self.run_g(self.LEAN + ["q"], sites=sites)                   # spends 0.0005
        r = self.run_g(self.LEAN + ["q"], sites=sites)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertIn("daily_cash_cap_usd", self.meter()[1]["why"])
        self.assertEqual(len(FakeGaents.calls), 1)

    def test_no_model_map_entry_stays_on_claude(self):
        r = self.run_g(["-p", "--output-format", "json", "--tools", "", "q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertIn("no model_map entry", self.meter()[0]["why"])

    # ------------------------------------------------------------------ refusals
    def test_agentic_calls_pass_through(self):
        sites = {"*": {"route": "gaents:same"}}
        for args, why in ((["-p", "--model", "haiku", "--allowedTools", "WebSearch", "--max-turns", "2", "q"], "--allowedTools"),
                          (["-p", "--model", "haiku", "q"], "tools on"),
                          (["-p", "--model", "haiku", "--tools", "Read", "q"], "--tools 'Read'"),
                          (["-p", "--model", "haiku", "--tools", "", "--mcp-config", "m.json", "q"], "--mcp-config"),
                          (["-p", "--model", "haiku", "--tools", "", "--dangerously-skip-permissions", "q"], "--dangerously"),
                          (["-p", "--model", "haiku", "--tools", "", "--output-format", "stream-json", "--verbose", "q"], "stream-json"),
                          (["--model", "haiku", "--tools", "", "q"], "no -p")):
            self.run_g(args, sites=sites)
            m = self.meter()[-1]
            self.assertEqual(m["route_taken"], "subscription", args)
            self.assertIn(why, m["why"])
        self.assertEqual(FakeGaents.calls, [])

    def test_default_tools_ok_lets_owner_route(self):
        r = self.run_g(["-p", "--model", "haiku", "q"], sites={"s": {"route": "gaents:same", "default_tools_ok": True}})
        self.assertEqual(r.stdout, "gaents-answer\n")

    def test_unknown_flag_passes_through(self):
        self.run_g(self.LEAN + ["--brand-new-flag", "q"], sites={"s": {"route": "gaents:same"}})
        self.assertIn("unknown flag", self.meter()[0]["why"])
        self.assertEqual(FakeGaents.calls, [])

    # ------------------------------------------------------------------ auto
    def test_auto_quota_falls_back(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(self.LEAN + ["q"], stdin="IN", mode="quota", sites=sites)
        self.assertEqual(r.returncode, 0)
        env = json.loads(r.stdout)
        self.assertEqual(env["result"], "gaents-answer")
        self.assertEqual(env["gaents"]["route"], "auto_fallback")
        self.assertEqual(FakeGaents.calls[0]["body"]["messages"][-1]["content"], "q\n\nIN")   # stdin reached both
        self.assertEqual(self.fake_calls()[0]["stdin"], "IN")
        m = self.meter()[0]
        self.assertTrue(m["fallback"])
        self.assertIn("quota", m["why"])

    def test_auto_auth_falls_back_text(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(["-p", "--tools", "", "q"], mode="auth", sites=sites)
        self.assertEqual(r.stdout, "gaents-answer\n")

    def test_auto_null_cap_means_no_fallback(self):
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites={"s": {"route": "auto", "fallback": "gaents/claude-haiku"}})
        env = json.loads(r.stdout)
        self.assertTrue(env["is_error"])
        self.assertIn("hit your session limit", env["result"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(FakeGaents.calls, [])
        self.assertEqual(self.meter()[0]["limit_kind"], "quota")

    def test_auto_other_failure_no_fallback(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(self.LEAN + ["q"], mode="other", sites=sites)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(FakeGaents.calls, [])

    def test_auto_ok_no_fallback(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(self.LEAN + ["q"], sites=sites)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(FakeGaents.calls, [])

    def test_auto_cap_reached_returns_subscription_error(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 0.0004}}
        self.run_g(self.LEAN + ["q"], mode="quota", sites=sites)
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites)
        self.assertTrue(json.loads(r.stdout)["is_error"])
        self.assertEqual(self.meter()[-2]["route_taken"], "fallback_skipped")
        self.assertEqual(len(FakeGaents.calls), 1)

    def test_auto_fallback_fails_returns_subscription_output(self):
        FakeGaents.mode = "err"
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites)
        self.assertIn("hit your session limit", json.loads(r.stdout)["result"])
        self.assertEqual(self.meter()[0]["route_taken"], "fallback_failed")

    def test_auto_limit_memo_skips_subscription(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, limit_memo_seconds=60)
        self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, limit_memo_seconds=60)
        self.assertEqual(len(self.fake_calls()), 1)                 # the 2nd call went straight to gaents
        self.assertEqual(len(FakeGaents.calls), 2)

    # ------------------------------------------------------------------ stop files
    def stop(self):
        (self.d / "ALL.STOP").write_text("org cap")

    def test_stop_file_sends_gaents_route_to_subscription(self):
        self.stop()
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(FakeGaents.calls, [])
        m = self.meter()[0]
        self.assertEqual(m["route_taken"], "subscription")
        self.assertIn("ALL.STOP", m["why"])

    def test_stop_file_blocks_auto_fallback(self):
        self.stop()
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 1}}
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites)
        self.assertTrue(json.loads(r.stdout)["is_error"])
        self.assertEqual(FakeGaents.calls, [])
        self.assertEqual(self.meter()[0]["route_taken"], "fallback_skipped")
        self.assertIn("ALL.STOP", self.meter()[0]["why"])

    def test_gaents_refusal_default_is_error(self):
        FakeGaents.mode = "broke"
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        self.assertTrue(json.loads(r.stdout)["is_error"])
        self.assertEqual(self.fake_calls(), [])

    def test_gaents_on_refusal_subscription(self):
        FakeGaents.mode = "broke"
        r = self.run_g(self.LEAN + ["q"], stdin="IN", sites={"s": {"route": "gaents:same", "on_refusal": "subscription"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(self.fake_calls()[0]["stdin"], "IN")
        m = self.meter()[0]
        self.assertIn("refused (402 insufficient_balance)", m["why"])
        self.assertEqual(m["chain"][0]["error"]["code"], "insufficient_balance")

    # ------------------------------------------------------------------ caps at the gate
    GATECAP = {"statuses": [429], "codes": ["account_cap"], "exit_code": 75, "subtype": "gate_cap"}

    def test_cap_at_gate_auto_falls_back_with_null_cap(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": None, "cap_at_gate": True}}
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, gate_cap=self.GATECAP)
        self.assertEqual(json.loads(r.stdout)["result"], "gaents-answer")
        self.assertEqual(len(FakeGaents.calls), 1)

    def test_cap_at_gate_ignores_client_cap(self):
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "daily_cash_cap_usd": 0.0001, "cap_at_gate": True}}
        self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, gate_cap=self.GATECAP)
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, gate_cap=self.GATECAP)
        self.assertEqual(json.loads(r.stdout)["result"], "gaents-answer")   # client cap would have skipped the 2nd fallback
        self.assertEqual(len(FakeGaents.calls), 2)

    def test_auto_gate_cap_is_a_yield(self):
        FakeGaents.mode = "gatecap"
        sites = {"s": {"route": "auto", "fallback": "gaents/claude-haiku", "cap_at_gate": True}}
        r = self.run_g(self.LEAN + ["q"], mode="quota", sites=sites, gate_cap=self.GATECAP)
        self.assertEqual(r.returncode, 75)
        env = json.loads(r.stdout)
        self.assertEqual((env["subtype"], env["is_error"], env["api_error_status"]), ("gate_cap", True, 429))
        m = self.meter()[-1]
        self.assertEqual((m["why"], m["route_taken"], m["rc"]), ("gate_cap", "none", 75))
        self.assertEqual(m["gate_cap"], {"cap_usd": 5.0, "spent_usd": 5.0012, "window": "day"})
        self.assertEqual(len(FakeGaents.calls), 1)                  # no second paid route
        self.assertEqual(len(self.fake_calls()), 1)                 # the subscription ran once (its limit), not again

    def test_gaents_route_gate_cap_yield_text(self):
        FakeGaents.mode = "gatecap"
        r = self.run_g(["-p", "--model", "haiku", "--tools", "", "q"], sites={"s": {"route": "gaents:same"}}, gate_cap=self.GATECAP)
        self.assertEqual(r.returncode, 75)
        self.assertIn("per-user cap reached at the gate", r.stderr)
        self.assertEqual(self.fake_calls(), [])

    def test_gaents_route_gate_cap_on_refusal_subscription(self):
        FakeGaents.mode = "gatecap"
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same", "on_refusal": "subscription"}}, gate_cap=self.GATECAP)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(self.meter()[0]["chain"][0]["error"]["code"], "account_cap")

    def test_auto_reverse_gate_cap_to_subscription(self):
        FakeGaents.mode = "gatecap"
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "auto-reverse", "cap_at_gate": True}}, gate_cap=self.GATECAP)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertIn("gate_cap", self.meter()[0]["why"])

    def test_no_cash_503_is_refusal_and_not_retried(self):
        FakeGaents.mode = "nocash"
        gs = json.loads((self.d / "gaents.json").read_text())
        gs.update(retry_503_max=3, retry_503_skip_codes=["no_cash"])
        (self.d / "gaents.json").write_text(json.dumps(gs))
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "auto-reverse", "cap_at_gate": True}},
                       refusal={"statuses": [402], "codes": ["no_cash"]})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(len(FakeGaents.calls), 1)                  # a standing refusal is not retried

    # ------------------------------------------------------------------ auto-reverse
    REV = {"s": {"route": "auto-reverse", "daily_cash_cap_usd": 1}}

    def test_auto_reverse_gaents_ok(self):
        r = self.run_g(self.LEAN + ["q"], sites=self.REV)
        env = json.loads(r.stdout)
        self.assertEqual(env["gaents"]["route"], "auto_reverse")
        self.assertEqual(self.fake_calls(), [])
        self.assertTrue(self.meter()[0]["recipe_hash"])

    def test_auto_reverse_refusal_to_subscription_text(self):
        FakeGaents.mode = "broke"
        r = self.run_g(["-p", "--model", "haiku", "--tools", "", "q"], stdin="IN", sites=self.REV)
        self.assertEqual(r.stdout, "sub-answer:IN\n")
        self.assertEqual(self.meter()[0]["route_taken"], "subscription")

    def test_auto_reverse_bad_request_is_not_refusal(self):
        FakeGaents.mode = "err"
        r = self.run_g(self.LEAN + ["q"], sites=self.REV)
        self.assertTrue(json.loads(r.stdout)["is_error"])
        self.assertEqual(self.fake_calls(), [])

    def test_auto_reverse_any_error(self):
        FakeGaents.mode = "err"
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "auto-reverse", "fallback_on": "any_error"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")

    def test_auto_reverse_stop_file(self):
        self.stop()
        r = self.run_g(self.LEAN + ["q"], sites=self.REV)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(FakeGaents.calls, [])

    def test_auto_reverse_cap(self):
        sites = {"s": {"route": "auto-reverse", "daily_cash_cap_usd": 0.0004}}
        self.run_g(self.LEAN + ["q"], sites=sites)
        r = self.run_g(self.LEAN + ["q"], sites=sites)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(len(FakeGaents.calls), 1)

    # ------------------------------------------------------------------ cli:<tool>, cache, ensemble, prompt caching
    def _cli(self, name="fakecli"):
        f = self.d / name
        f.write_text(FAKE_CLI)
        f.chmod(0o755)
        self.cli_log = self.d / "cli.jsonl"
        os.environ["FAKE_CLI_LOG"] = str(self.cli_log)
        return str(f)

    def cli_settings(self, **tools):
        return {"cli_tools": tools, "cli_route": {"cwd": str(self.d / "cwd"), "timeout_s": 20,
                "auth_error_regex": "(Please visit the following URL to authorize|Not signed in)"}}

    def cli_calls(self):
        return [json.loads(l) for l in self.cli_log.read_text().splitlines()] if self.cli_log.exists() else []

    def test_cli_json_tool_answers_like_claude(self):
        exe = self._cli()
        st = self.cli_settings(fake={"cmd": [exe, "-p", "{prompt}", "-o", "json"], "prompt_via": "arg", "parse": {"kind": "json", "text_keys": ["response"]}})
        sp = self.d / "s.txt"
        sp.write_text("SYS")
        r = self.run_g(self.LEAN + ["--system-prompt-file", str(sp), "Q"], stdin="IN", sites={"s": {"route": "cli:fake"}}, **st)
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertEqual((env["result"], env["total_cost_usd"], env["cost_basis"]), ("cli-answer", 0, "cli_subscription:fake"))
        c = self.cli_calls()[0]
        self.assertIn("SYS", c["prompt"])            # no system_flag: system folded into the prompt
        self.assertIn("Q\n\nIN", c["prompt"])
        self.assertEqual(c["stdin"], "")              # prompt_via arg: stdin stays empty (gemini's OAuth prompt reads stdin)
        m = self.meter()[0]
        self.assertEqual((m["route_taken"], m["cost_usd"]), ("cli:fake", 0))
        self.assertEqual(self.fake_calls(), [])

    def test_cli_file_output_and_stdin_prompt(self):
        exe = self._cli()
        st = self.cli_settings(fx={"cmd": [exe, "exec", "-o", "{out_file}", "-"], "prompt_via": "stdin", "parse": {"kind": "file"}})
        r = self.run_g(["-p", "--tools", "", "hello"], sites={"s": {"route": "cli:fx"}}, **st)
        self.assertEqual(r.stdout.strip(), "cli-answer", r.stderr)
        self.assertEqual(self.cli_calls()[0]["stdin"], "hello")

    def test_cli_absent_tool_falls_to_subscription(self):
        st = self.cli_settings(nope={"cmd": ["/nonexistent/tool-x", "-p", "{prompt}"], "prompt_via": "arg"})
        r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "cli:nope"}}, **st)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        m = self.meter()[0]
        self.assertEqual(m["route_taken"], "subscription")
        self.assertEqual(m["chain"][0]["error"]["code"], "cli_absent")

    def test_cli_not_logged_in_then_none(self):
        exe = self._cli()
        os.environ["FAKE_CLI_MODE_FAKECLI"] = "auth"
        try:
            st = self.cli_settings(fake={"cmd": [exe, "-p", "{prompt}", "-o", "json"], "prompt_via": "arg", "parse": {"kind": "json"}})
            r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "cli:fake", "then": "none"}}, **st)
        finally:
            os.environ.pop("FAKE_CLI_MODE_FAKECLI")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cli_auth", json.loads(r.stdout)["result"])
        self.assertEqual(self.fake_calls(), [])

    def test_cli_unparseable_then_gaents(self):
        exe = self._cli()
        os.environ["FAKE_CLI_MODE_FAKECLI"] = "garbage"
        try:
            st = self.cli_settings(fake={"cmd": [exe, "-p", "{prompt}", "-o", "json"], "prompt_via": "arg", "parse": {"kind": "json"}})
            r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "cli:fake", "then": "gaents:same"}}, **st)
        finally:
            os.environ.pop("FAKE_CLI_MODE_FAKECLI")
        self.assertEqual(json.loads(r.stdout)["result"], "gaents-answer")
        self.assertEqual(self.meter()[0]["chain"][0]["error"]["code"], "cli_failed")

    def test_cache_hit_replays_gaents_answer_at_zero_cost(self):
        sites = {"s": {"route": "gaents:same", "cache": True}}
        st = {"cache": {"dir": str(self.d / "cache"), "ttl_s": 3600}}
        r1 = self.run_g(self.LEAN + ["Q"], stdin="IN", sites=sites, **st)
        r2 = self.run_g(self.LEAN + ["Q"], stdin="IN", sites=sites, **st)
        self.assertEqual(len(FakeGaents.calls), 1)
        e1, e2 = json.loads(r1.stdout), json.loads(r2.stdout)
        self.assertEqual(e1["result"], e2["result"])
        self.assertEqual(e2["total_cost_usd"], 0)
        self.assertEqual(e2["gclaude_cache"]["original_cost_usd"], 0.0005)
        m = self.meter()
        self.assertEqual((m[0]["cache"], m[1]["route_taken"], m[1]["cost_basis"]), ("miss", "cache", "cache"))
        self.assertEqual(m[1]["cache_original_route"], "gaents:gaents/claude-haiku")
        r3 = self.run_g(self.LEAN + ["Q"], stdin="OTHER", sites=sites, **st)   # different stdin = different recipe
        self.assertEqual(len(FakeGaents.calls), 2)
        self.assertEqual(r3.returncode, 0)

    def test_cache_subscription_text_route(self):
        sites = {"s": {"route": "subscription", "cache": {"ttl_s": 3600}}}
        st = {"cache": {"dir": str(self.d / "cache")}}
        r1 = self.run_g(["-p", "--tools", "", "x"], stdin="piped", sites=sites, **st)
        r2 = self.run_g(["-p", "--tools", "", "x"], stdin="piped", sites=sites, **st)
        self.assertEqual(r1.stdout, r2.stdout)
        self.assertEqual(r1.stdout.strip(), "sub-answer:piped")
        self.assertEqual(len(self.fake_calls()), 1)

    def test_cache_ttl_expired_and_errors_not_stored(self):
        sites = {"s": {"route": "gaents:same", "cache": {"ttl_s": 0}}}
        st = {"cache": {"dir": str(self.d / "cache")}}
        self.run_g(self.LEAN + ["Q"], sites=sites, **st)
        time.sleep(0.05)
        self.run_g(self.LEAN + ["Q"], sites=sites, **st)
        self.assertEqual(len(FakeGaents.calls), 2)                     # ttl 0 = always stale
        FakeGaents.mode = "err"
        sites2 = {"s": {"route": "gaents:same", "cache": {"ttl_s": 3600}}}
        self.run_g(self.LEAN + ["E"], sites=sites2, **st)
        FakeGaents.mode = "ok"
        r = self.run_g(self.LEAN + ["E"], sites=sites2, **st)
        self.assertEqual(json.loads(r.stdout)["result"], "gaents-answer")   # the error was not cached

    def test_cache_skipped_for_temperature_and_agentic(self):
        sites = {"s": {"route": "gaents:same", "cache": True, "chat_opts": {"temperature": 0.7}}}
        st = {"cache": {"dir": str(self.d / "cache")}}
        self.run_g(self.LEAN + ["Q"], sites=sites, **st)
        self.run_g(self.LEAN + ["Q"], sites=sites, **st)
        self.assertEqual(len(FakeGaents.calls), 2)
        self.assertIn("temperature", self.meter()[0]["cache"])
        r = self.run_g(["-p", "--allowedTools", "Bash", "x"], sites={"s": {"route": "gaents:same", "cache": True}}, **st)
        self.assertEqual(self.meter()[-1]["route_taken"], "subscription")
        self.assertIn("agentic", self.meter()[-1]["cache"])

    def test_cli_error_and_answer_in_one_object_is_an_answer(self):
        exe = self.d / "both"
        exe.write_text("#!/bin/sh\necho '{\"error\": \"a warning\", \"result\": \"the answer\"}'\n")
        exe.chmod(0o755)
        st = self.cli_settings(both={"cmd": [str(exe), "{prompt}"], "prompt_via": "arg", "parse": {"kind": "json"}})
        r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "cli:both", "then": "none"}}, **st)
        self.assertEqual(json.loads(r.stdout)["result"], "the answer")

    def test_cli_prompt_file_is_private_and_never_left_behind(self):
        ok, bad = self.d / "readsit", self.d / "badexec"
        ok.write_text("#!/bin/sh\nstat -c %a \"$1\" 2>/dev/null || stat -f %Lp \"$1\"\n")
        bad.write_text("#!/nonexistent/interpreter\n")
        for exe, want in ((ok, "600"), (bad, "cli_exec_failed")):
            with self.subTest(exe=exe.name):
                exe.chmod(0o755)
                st = self.cli_settings(t={"cmd": [str(exe), "{prompt_file}"], "prompt_via": "file", "parse": {"kind": "text"}})
                st["cli_route"]["tmp_dir"] = str(self.d)
                r = self.run_g(self.LEAN + ["SECRET PROMPT"], sites={"s": {"route": "cli:t", "then": "none"}}, **st)
                self.assertIn(want, json.loads(r.stdout)["result"])
                self.assertEqual(list(self.d.rglob(".gclaude-*")), [])

    def test_error_envelope_never_says_success(self):
        g = load_gclaude()
        self.assertEqual(g.text_envelope("x", True, None, 0, 0, None, "k", {})["subtype"], "error_during_execution")
        self.assertEqual(g.text_envelope("x", False, None, 0, 0, None, "k", {})["subtype"], "success")

    def test_unreadable_state_file_is_kept_and_closes_capped_paid_routes(self):
        state = self.d / "state.json"
        for raw in ('{"cash": {"2026', "[1]"):
            with self.subTest(raw=raw):
                state.write_text(raw)
                r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same", "daily_cash_cap_usd": 5}})
                self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
                self.assertEqual(FakeGaents.calls, [])
                self.assertIn("not readable JSON", r.stderr)
                self.assertEqual(state.read_text(), raw)
        self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})       # no cap: the call goes out, the file stays
        self.assertEqual((len(FakeGaents.calls), state.read_text()), (1, "[1]"))

    def test_state_file_over_one_megabyte_keeps_its_counters(self):
        g, p = load_gclaude(), self.d / "big.json"
        p.write_text(json.dumps({"pad": "x" * (2 << 20), "cash": {g._today(): {"s": 1.5}}}))
        s = {"state_file": str(p)}
        g.add_cash(s, "s", 0.25)
        self.assertEqual(g.cash_spent_today(s, "s"), 1.75)
        g._locked_json(p, lambda d: ({"a": 1}, None))                              # a shorter file leaves no tail
        self.assertEqual(json.loads(p.read_text()), {"a": 1})

    def test_site_policy_exact_key_then_glob_order(self):
        g = load_gclaude()
        s = {"sites": {"a:*": {"route": "auto"}, "a:b": {"route": "gaents:x"}, "_note": "text", "a:c*": {"route": "gaents:y"}}}
        self.assertEqual([g.site_policy(x, s)["matched"] for x in ("a:b", "a:c1", "_note", "z")], ["a:b", "a:*", "default", "default"])

    def test_ensemble_majority(self):
        a, b = self._cli("clia"), self._cli("clib")
        os.environ["FAKE_CLI_ANS_CLIA"] = "Yes"
        os.environ["FAKE_CLI_ANS_CLIB"] = " yes "
        try:
            st = self.cli_settings(a={"cmd": [a, "-p", "{prompt}", "-o", "json"], "prompt_via": "arg", "parse": {"kind": "json"}},
                                   b={"cmd": [b, "-p", "{prompt}", "-o", "json"], "prompt_via": "arg", "parse": {"kind": "json"}})
            r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "ensemble", "arms": ["gaents:same", "cli:a", "cli:b"],
                                                          "pick": "majority"}}, **st)
        finally:
            os.environ.pop("FAKE_CLI_ANS_CLIA"), os.environ.pop("FAKE_CLI_ANS_CLIB")
        env = json.loads(r.stdout)
        self.assertIn(env["ensemble"]["chosen"], ("cli:a", "cli:b"))
        self.assertEqual(env["ensemble"]["agreement"], 2)
        self.assertEqual(env["total_cost_usd"], 0.0005)                  # sum of arms (gaents arm paid, CLIs 0)
        m = self.meter()[0]
        self.assertEqual((m["route_taken"], m["cost_usd"], m["cash_cost_usd"], len(m["arms"])), ("ensemble", 0.0005, 0.0005, 3))
        cash = json.loads((self.d / "state.json").read_text())["cash"]
        self.assertEqual(list(cash.values())[0]["s"], 0.0005)              # paid arm counted toward the site's daily cap

    def test_ensemble_first_valid_with_schema_and_stop(self):
        (self.d / "ALL.STOP").write_text("x")
        FakeGaents.answer = '{"a": 1}'
        r = self.run_g(self.LEAN + ["--json-schema", '{"type":"object"}', "Q"],
                       sites={"s": {"route": "ensemble", "arms": ["gaents:same", "subscription"]}})
        env = json.loads(r.stdout)
        self.assertEqual(r.returncode, 1)                                   # subscription arm's 'sub-answer' is not JSON
        self.assertEqual(FakeGaents.calls, [])                              # paid arm stopped
        arms = {x["arm"]: x for x in self.meter()[0]["chain"][0]["arms"]}
        self.assertEqual(arms["gaents:same"]["error"]["code"], "stopped")
        (self.d / "ALL.STOP").unlink()
        r = self.run_g(self.LEAN + ["--json-schema", '{"type":"object"}', "Q"],
                       sites={"s": {"route": "ensemble", "arms": ["gaents:same", "subscription"], "then": "none"}})
        env = json.loads(r.stdout)
        self.assertEqual((env["ensemble"]["chosen"], env["structured_output"]), ("gaents:same", {"a": 1}))

    def test_cache_never_holds_agentic_or_interactive_calls_on_a_subscription_site(self):
        sites = {"s": {"route": "subscription", "cache": True}}
        st = {"cache": {"dir": str(self.d / "cache"), "ttl_s": 3600}}
        for args in (["-p", "--tools", "", "--resume", "abc", "x"], ["-p", "x"], ["--tools", "", "x"], ["-p", "--tools", "", "--new-flag", "x"]):
            with self.subTest(args=args):
                before = len(self.fake_calls())
                self.run_g(args, sites=sites, **st)
                self.run_g(args, sites=sites, **st)
                self.assertEqual(len(self.fake_calls()) - before, 2)
                self.assertIn("skipped", self.meter()[-1]["cache"])

    def _slow(self, name, secs):
        p = self.d / name
        p.write_text(f"#!/bin/sh\nexec sleep {secs}\n")
        p.chmod(0o755)
        return str(p)

    def test_ensemble_timeout_bounds_the_wait(self):
        st = self.cli_settings(slow={"cmd": [self._slow("slowcli", 20), "{prompt}"], "prompt_via": "arg", "parse": {"kind": "json"}})
        t0 = time.time()
        r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "ensemble", "arms": ["gaents:same", "cli:slow"], "timeout_s": 1}}, **st)
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(json.loads(r.stdout)["ensemble"]["chosen"], "gaents:same")
        arms = {a["arm"]: a for a in self.meter()[0]["arms"]}
        self.assertIn(arms["cli:slow"]["error"]["code"], ("cli_timeout", "ensemble_timeout"))

    def test_ensemble_counts_paid_arms_without_a_valid_answer_and_obeys_the_cap(self):
        FakeGaents.answer = "not json"
        sites = {"s": {"route": "ensemble", "arms": ["gaents:same"], "then": "none", "daily_cash_cap_usd": 0.0004}}
        args = self.LEAN + ["--json-schema", '{"type":"object"}', "Q"]
        self.run_g(args, sites=sites)
        cash = json.loads((self.d / "state.json").read_text())["cash"]
        self.assertEqual(list(cash.values())[0]["s"], 0.0005)
        self.run_g(args, sites=sites)
        self.assertEqual(len(FakeGaents.calls), 1)                          # second run: cap reached, nothing sent
        self.assertEqual(self.meter()[-1]["chain"][0]["arms"][0]["error"]["code"], "cap")

    def test_shim_without_a_real_claude_fails_instead_of_calling_itself(self):
        import shutil
        for kind in ("symlink", "copy"):
            with self.subTest(kind=kind):
                b = self.d / kind
                b.mkdir()
                if kind == "symlink":
                    (b / "claude").symlink_to(GCLAUDE)
                else:
                    shutil.copy2(GCLAUDE, b / "claude")
                r = self.run_g(["-p", "x"], env_extra={"PATH": str(b)}, real_claude=None)
                self.assertEqual(r.returncode, 127, r.stderr)
                self.assertIn("real claude not found", r.stderr)

    def test_ensemble_without_arms_stays_on_claude(self):
        r = self.run_g(self.LEAN + ["Q"], sites={"s": {"route": "ensemble"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertIn("no arms", self.meter()[0]["why"])

    def test_claude_alias_marks_system_prompt_for_caching(self):
        st = {"cache_system_prompt_aliases": ["gaents/claude-*"], "model_map": {"haiku": "gaents/claude-haiku", "glm": "gaents/glm-flash"}}
        args = ["-p", "--output-format", "json", "--tools", "", "--system-prompt", "BIG SYSTEM", "Q"]
        r = self.run_g(["--model", "haiku"] + args, sites={"s": {"route": "gaents:same"}}, **st)
        self.assertEqual(r.returncode, 0, r.stderr)
        msgs = FakeGaents.calls[0]["body"]["messages"]
        self.assertEqual(msgs[0]["content"], [{"type": "text", "text": "BIG SYSTEM", "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(msgs[1]["content"], "Q")
        m = self.meter()[0]
        self.assertEqual((m["cache_system_prompt"], m["cached_tokens"], m["cache_discount_usd"]), (True, 9, 0.000004))
        self.assertEqual(json.loads(r.stdout)["usage"]["cache_read_input_tokens"], 9)
        self.run_g(["--model", "glm"] + args, sites={"s": {"route": "gaents:same"}}, **st)
        self.assertEqual(FakeGaents.calls[1]["body"]["messages"][0]["content"], "BIG SYSTEM")
        self.assertFalse(self.meter()[1]["cache_system_prompt"])
        self.run_g(["--model", "haiku"] + args, sites={"s": {"route": "gaents:same", "cache_system_prompt": False}}, **st)
        self.assertEqual(FakeGaents.calls[2]["body"]["messages"][0]["content"], "BIG SYSTEM")

    # ------------------------------------------------------------------ effort
    def test_effort_sent_to_gate_and_metered(self):
        r = self.run_g(self.LEAN + ["--effort", "medium", "q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(FakeGaents.calls[0]["body"]["reasoning_effort"], "medium")
        self.assertNotIn("NOT applied", r.stderr)
        m = self.meter()[0]
        self.assertEqual((m["effort_requested"], m["effort_source"], m["effort_applied"]), ("medium", "flag", True))
        self.assertIsNone(m["effort_not_applied"])

    def test_effort_not_applied_warns_and_meters(self):
        FakeGaents.mode = "effort_not_applied"
        r = self.run_g(self.LEAN + ["--effort", "max", "q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["result"], "gaents-answer")
        warn = [l for l in r.stderr.splitlines() if "NOT applied" in l]
        self.assertEqual(len(warn), 1)
        self.assertIn("'max'", warn[0])
        m = self.meter()[0]
        self.assertEqual((m["effort_requested"], m["effort_applied"]), ("max", False))
        self.assertEqual(m["effort_not_applied"]["requested"], "max")
        self.assertEqual(json.loads(r.stdout)["gaents"]["effort_applied"], False)

    def test_effort_warning_configurable_off(self):
        FakeGaents.mode = "effort_not_applied"
        r = self.run_g(self.LEAN + ["--effort", "max", "q"], sites={"s": {"route": "gaents:same"}},
                       effort={"warn_stderr": False})
        self.assertNotIn("NOT applied", r.stderr)
        self.assertEqual(self.meter()[0]["effort_applied"], False)    # still recorded, never silent in the meter

    def test_effort_site_pin_gaents_and_subscription(self):
        sites = {"s": {"route": "gaents:same", "effort": "low"}, "sub": {"route": "subscription", "effort": "high"}}
        self.run_g(self.LEAN + ["q"], sites=sites)
        self.assertEqual(FakeGaents.calls[0]["body"]["reasoning_effort"], "low")
        self.assertEqual(self.meter()[0]["effort_source"], "site_pin")
        r = self.run_g(self.LEAN + ["q"], site="sub", sites=sites)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.fake_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        m = self.meter()[1]
        self.assertEqual((m["route_taken"], m["effort_requested"], m["effort_applied"]), ("subscription", "high", True))

    def test_effort_caller_beats_pin_unless_overridden(self):
        sites = {"s": {"route": "gaents:same", "effort": "low"}}
        self.run_g(self.LEAN + ["--effort", "medium", "q"], sites=sites)
        self.assertEqual(FakeGaents.calls[-1]["body"]["reasoning_effort"], "medium")
        self.run_g(self.LEAN + ["--effort=medium", "q"], sites=sites, effort={"site_pin_overrides_caller": True})
        self.assertEqual(FakeGaents.calls[-1]["body"]["reasoning_effort"], "low")

    def test_effort_not_sent_when_disabled_is_metered_false(self):
        r = self.run_g(self.LEAN + ["--effort", "low", "q"], sites={"s": {"route": "gaents:same"}}, effort={"send_on_gaents": False})
        self.assertNotIn("reasoning_effort", FakeGaents.calls[0]["body"])
        self.assertIn("NOT applied", r.stderr)
        self.assertEqual(self.meter()[0]["effort_applied"], False)

    def test_no_effort_rows_carry_null_fields(self):
        self.run_g(self.LEAN + ["q"])
        self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        self.assertNotIn("reasoning_effort", FakeGaents.calls[0]["body"])
        for m in self.meter():
            self.assertIsNone(m["effort_requested"])
            self.assertIsNone(m["effort_applied"])

    # ------------------------------------------------------------------ configurable backend (env vars)
    def test_backend_from_env_bearer_key(self):
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(r.returncode, 0, r.stderr)
        h = FakeGaents.calls[0]["headers"]
        self.assertEqual(h.get("Authorization"), "Bearer test-key-not-real")
        self.assertEqual({k.lower() for k in h if k.lower().startswith("x-") and not k.lower().startswith("x-gaents-")}, set())
        self.assertEqual(FakeGaents.calls[0]["path"], "/v1/chat/completions")
        self.assertEqual(json.loads(r.stdout)["gaents"]["base_url"], self.base)

    def test_no_api_key_is_an_error_not_a_crash(self):
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "auto-reverse", "fallback_on": "any_error"}},
                       env_extra={"GAENTS_API_KEY": ""})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(self.meter()[0]["chain"][0]["error"]["code"], "no_key")
        self.assertEqual(FakeGaents.calls, [])

    def test_unreachable_base_url_is_a_failed_route(self):
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}}, env_extra={"GAENTS_BASE_URL": "http://127.0.0.1:9"})
        self.assertEqual(r.returncode, 1)
        self.assertTrue(json.loads(r.stdout)["is_error"])

    def test_call_site_header_can_be_switched_off(self):
        self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}})
        self.assertEqual(FakeGaents.calls[0]["headers"].get("X-Gaents-Call-Site"), "s")
        self.run_g(self.LEAN + ["q"], sites={"s": {"route": "gaents:same"}}, send_call_site_header=False)
        self.assertNotIn("X-Gaents-Call-Site", FakeGaents.calls[1]["headers"])

    def test_agent_route_is_not_supported_stays_on_claude(self):
        r = self.run_g(self.LEAN + ["q"], sites={"s": {"route": "agent:someone"}})
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertIn("unknown route", self.meter()[0]["why"])

    def test_example_settings_file_loads(self):
        env = {**os.environ, "GCLAUDE_SETTINGS": str(HERE / "gclaude.example.json"), "HOME": str(self.d)}
        r = subprocess.run([sys.executable, GCLAUDE, "--gclaude-explain"] + self.LEAN + ["q"], capture_output=True, text=True,
                           env={**env, "GCLAUDE_CALL_SITE": "example-gateway:x"})
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d["route"], d["alias"]), ("gaents", "gaents/claude-haiku"))

    def test_no_settings_file_means_plain_claude(self):
        import shutil
        bare = self.d / "bare"
        bare.mkdir()
        for f in ("gclaude", "gaents.py"):
            shutil.copy(HERE / f, bare / f)
        env = {k: v for k, v in os.environ.items() if k != "GCLAUDE_SETTINGS"}
        env.update(GCLAUDE_REAL_CLAUDE=str(self.d / "claude"), FAKE_LOG=str(self.fake_log), FAKE_MODE="ok", GCLAUDE_CALL_SITE="s")
        r = subprocess.run([sys.executable, str(bare / "gclaude")] + self.LEAN + ["q"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["result"], "sub-answer")
        self.assertEqual(FakeGaents.calls, [])

    def test_explain_shows_stop(self):
        self.stop()
        r = self.run_g(["--gclaude-explain"] + self.LEAN + ["q"], sites=self.REV)
        self.assertTrue(json.loads(r.stdout)["stop_file"].endswith("ALL.STOP"))

    def test_summary(self):
        self.run_g(self.LEAN + ["q"])
        env = {**os.environ, "GCLAUDE_SETTINGS": str(self.d / "g.json")}
        out = subprocess.run([sys.executable, GCLAUDE, "--gclaude-summary"], capture_output=True, text=True, env=env).stdout
        self.assertIn("subscription", out)

    def test_summary_since_and_median(self):
        import datetime as dt
        t = dt.datetime(2026, 12, 1, 0, 30, tzinfo=dt.timezone.utc).timestamp()
        (self.d / "meter.jsonl").write_text("".join(json.dumps({"ts": t, "call_site": "s", "route_taken": "r", "rc": 0,
                                                                 "latency_ms": ms}) + "\n" for ms in (100, 200, 300, 1000)))
        (self.d / "g.json").write_text(json.dumps(self.settings))
        env = {**os.environ, "GCLAUDE_SETTINGS": str(self.d / "g.json")}

        def run(*a):
            return subprocess.run([sys.executable, GCLAUDE, "--gclaude-summary", *a], capture_output=True, text=True, env=env)
        row = run().stdout.splitlines()[1].split("\t")
        self.assertEqual((row[3], row[-1]), ("4", "250"))
        for since, lines in (("2026-12-01", 2), ("2026-12-01T01:00:00", 1), ("2026-12-01T01:00:00+02:00", 2),
                             ("2026-12-01T01:00:00Z", 1)):                          # 01:00+02:00 = 23:00Z the day before
            with self.subTest(since=since):
                self.assertEqual(len(run("--since", since).stdout.splitlines()), lines)
        for bad in (["--since"], ["--since", "yesterday"]):
            with self.subTest(args=bad):
                r = run(*bad)
                self.assertEqual((r.returncode, "ISO date" in r.stderr, "Traceback" in r.stderr), (2, True, False))


def load_gclaude():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("gclaude_mod_t", GCLAUDE)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("gclaude_mod_t", loader))
    loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    unittest.main()


def test_meter_join_env_copies_run_id_and_step(tmp_path, monkeypatch):
    """Meter rows carry fields copied from env vars named in meter_join_env, when set."""
    import importlib.machinery, importlib.util, json as _json, pathlib as _pl
    loader = importlib.machinery.SourceFileLoader("gclaude_mod_join", str(_pl.Path(__file__).parent.parent / "gclaude"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("gclaude_mod_join", loader))
    loader.exec_module(mod)
    log = tmp_path / "m.jsonl"
    monkeypatch.setenv("RUN_ID", "r42")
    monkeypatch.delenv("STEP", raising=False)
    mod.meter({"meter_log": str(log), "meter_join_env": {"run_id": "RUN_ID", "step": "STEP"}}, {"call_site": "x"})
    row = _json.loads(log.read_text())
    assert row["run_id"] == "r42" and "step" not in row and row["call_site"] == "x"


def test_main_model_rules_unit():
    import importlib.machinery, importlib.util, pathlib as _pl
    loader = importlib.machinery.SourceFileLoader("gclaude_mod_mm", str(_pl.Path(__file__).parent.parent / "gclaude"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("gclaude_mod_mm", loader))
    loader.exec_module(mod)
    mu = {"claude-haiku-5-5": {"inputTokens": 9, "outputTokens": 99}, "claude-opus-5-5": {"inputTokens": 3, "outputTokens": 4}}
    assert mod.main_model(mu, {}, "claude-opus-5-5") == ("claude-opus-5-5", "asked")
    assert mod.main_model(mu, {}, "claude-opus-5-5[1m]") == ("claude-opus-5-5", "asked")
    assert mod.main_model(mu, {}, "OPUS") == ("claude-opus-5-5", "asked")
    assert mod.main_model(mu, {"input_tokens": 3, "output_tokens": 4}, "gpt") == ("claude-opus-5-5", "usage_match")
    assert mod.main_model(mu, {}, None) == ("claude-haiku-5-5", "most_output")
    two_opus = {"claude-opus-5-5": {"outputTokens": 1}, "claude-opus-5-6": {"outputTokens": 2}}
    assert mod.main_model(two_opus, {}, "opus") == ("claude-opus-5-6", "most_output")
    assert mod.main_model({}, {}, "opus") == (None, None)
