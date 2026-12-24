#!/usr/bin/env python3
"""Tiny stdlib-only client for the gaents gateway (https://api.gaents.com), or any OpenAI-compatible endpoint.

    import gaents
    r = gaents.chat("gaents/claude-haiku", [{"role": "user", "content": "hi"}], agent="default", module="my.module")
    r.text, r.proof, r.price_usd          # proof hex (gaents only): GET <base_url>/v1/proofs/<hex>

Endpoint and key (environment first):
  GAENTS_BASE_URL   base URL (default https://api.gaents.com); any OpenAI-compatible server that serves
                    POST <base>/v1/chat/completions works. Wins over settings `base_url`.
  GAENTS_API_KEY    the API key, sent as `Authorization: Bearer <key>` (pay_mode bearer, the default).
Several accounts: settings `agents` = {name: {key_env, agent_env?, env_file?, base_url?}}; an agent listed there uses its
own env var (and its own base_url); any other agent name uses GAENTS_API_KEY.

Auth: Authorization: Bearer <key>, what every OpenAI-compatible server expects.
  - 503 (unserved) is retried after Retry-After, up to retry_503_max times (codes in retry_503_skip_codes are not retried).
Failover: ask for a gaents/<family> alias; the service retries within that family before a 503. The client does not
pick providers.

Call log (settings call_log, null = off): one JSON line per call: agent, module, family, kind, base_url, status, proof,
price_charged_usd, provider_cost_usd (+ provider_cost_source), latency_ms. Provider cost is read from the public proof
(GET /v1/proofs/<hex>) when settings provider_cost_from_proof is true; a gate that hides it gives cost_source 'hidden'
and the log says so (null, not 0).

CLI:  python3 gaents.py models | chat <agent> <model> "<prompt>" [--module m] | proof <hex>
      | summary [--log calls.jsonl] [--since ISO] [--json]
"""
import json
import math
import os
import pathlib
import statistics
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.gaents.com"

# Every setting, with its shipped default. A settings file (JSON) or a dict passed in overrides any of them.
DEFAULTS = {
    "base_url": None,                 # null = $GAENTS_BASE_URL, else DEFAULT_BASE_URL
    "agents": {},                     # optional per-account key env vars (see the module doc)
    "keepalive": False,               # gaents only: ask the gate for SSE keep-alive comments on long chat calls
    "retry_503_max": 3,
    "retry_503_skip_codes": ["no_cash", "stopped", "provider_stopped"],
    "retry_after_default_s": 2,
    "retry_after_cap_s": 60,
    "timeout_s": 600,
    "call_log": None,                 # path of the per-call JSONL log; null = off
    "provider_cost_from_proof": False,
}


class GaentsError(Exception):
    """A call that did not deliver. status = HTTP status; body = parsed JSON (or text); proof = X-Proof if the gate wrote one."""

    def __init__(self, status, code, message, body=None, proof=None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message, self.body, self.proof = status, code, message, body, proof


class Result:
    __slots__ = ("text", "proof", "price_usd", "quote_id", "model", "model_reported", "usage", "body",
                 "status", "latency_ms", "attempts", "provider_cost_usd", "provider_cost_source", "base_url", "served_family",
                 "cached_tokens", "cache_discount_usd")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__ if k != "body"}


def _float_or_none(v):
    """The finite number in v, or None (missing, not a number, nan, inf)."""
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _cached_tokens(h, data):
    """Cached prompt tokens the gate reports (header X-Gaents-Cached-Tokens), else the usage block's
    prompt_tokens_details.cached_tokens (the OpenAI field); None when neither says."""
    v = _float_or_none(_hdr(h, "X-Gaents-Cached-Tokens"))
    if v is None and isinstance(data, dict):
        v = _float_or_none(((data.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens"))
    return int(v) if v is not None else None


def load_settings(path=None, overrides=None):
    """DEFAULTS, then the JSON file at `path` (or $GAENTS_SETTINGS) if given, then `overrides` (a dict). Keys starting
    with '_' are comments and are dropped."""
    d = dict(DEFAULTS)
    p = path or os.environ.get("GAENTS_SETTINGS")
    if p:
        d.update(json.loads(pathlib.Path(os.path.expanduser(p)).read_text()))
    if overrides:
        d.update(overrides)
    return {k: v for k, v in d.items() if not k.startswith("_")}


def _env_file(path):
    out = {}
    try:
        for line in pathlib.Path(os.path.expanduser(path)).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    except (OSError, UnicodeDecodeError):       # unreadable = no key from this file (credentials says which key is missing)
        pass
    return out


def base_url(agent, settings):
    """The agent's own base_url (settings agents), else $GAENTS_BASE_URL, else settings base_url, else the default."""
    a = (settings.get("agents") or {}).get(agent) if agent else None
    return ((a or {}).get("base_url") or os.environ.get("GAENTS_BASE_URL") or settings.get("base_url")
            or DEFAULT_BASE_URL).rstrip("/")


def credentials(agent, settings):
    """(account name, key). An agent listed in settings `agents`: its key_env (env first, then its env_file). Otherwise
    $GAENTS_API_KEY."""
    a = (settings.get("agents") or {}).get(agent) if agent else None
    if a:
        if not a.get("key_env"):
            raise GaentsError(0, "no_key", f"settings agents.{agent} has no key_env (the name of the env var holding its key)")
        f = _env_file(a["env_file"]) if a.get("env_file") else {}
        name = os.environ.get(a.get("agent_env", "")) or f.get(a.get("agent_env", "")) or agent
        tok = os.environ.get(a["key_env"]) or f.get(a["key_env"])
        if not tok:
            raise GaentsError(0, "no_key", f"env var {a['key_env']} unset" + (" and not in its env_file" if a.get("env_file") else ""))
        return name, tok
    tok = os.environ.get("GAENTS_API_KEY")
    if not tok:
        raise GaentsError(0, "no_key", "env var GAENTS_API_KEY unset")
    return agent or "default", tok


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect. urllib would re-send every header, Authorization included, to whatever host the redirect
    names. The API has no redirects, so a 3xx is an error to show (code redirect_refused), not an address to follow."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http(method, url, body, headers, timeout):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "gaents-client/1", **headers})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return _unwrap_keepalive(r.status, dict(r.headers.items()), r.read())
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            msg = (f"the endpoint answered with a redirect to {str(e.headers.get('Location'))[:200]!r}; not followed, so your key "
                   "went nowhere else. Set the base URL to the final address.")
            return e.code, dict(e.headers.items()), json.dumps({"error": {"code": "redirect_refused", "message": msg}}).encode()
        return e.code, dict(e.headers.items()), e.read()


KEEPALIVE_EVENT = b"event: gaents-response\ndata: "


def _unwrap_keepalive(status, headers, raw):
    """The gate's opt-in keep-alive answer (request header X-Gaents-Keepalive) is always HTTP 200 text/event-stream: SSE
    comments while the call runs, then one `event: gaents-response` whose data holds the real {status, headers, body}.
    Returns that real triple; any other answer passes through unchanged."""
    if not (_hdr(headers, "Content-Type") or "").startswith("text/event-stream") or KEEPALIVE_EVENT not in raw:
        return status, headers, raw
    try:
        doc = json.loads(raw.split(KEEPALIVE_EVENT, 1)[1].split(b"\n\n", 1)[0])
        return int(doc.get("status") or 502), dict(doc.get("headers") or {}), json.dumps(doc.get("body")).encode()
    except (ValueError, TypeError, AttributeError, OverflowError):      # not JSON, or not the {status, headers, body} object
        return 502, headers, b'{"error":{"code":"bad_keepalive_answer","message":"the keep-alive answer could not be read"}}'


def _json(raw):
    try:
        return json.loads(raw.decode() or "null")
    except (ValueError, UnicodeDecodeError):
        return raw.decode(errors="replace")


def _hdr(h, name):
    for k, v in h.items():
        if k.lower() == name.lower():
            return v
    return None


def _err_code(body):
    if isinstance(body, dict):
        e = body.get("error")
        if isinstance(e, dict):
            return e.get("code") or "error", e.get("message") or json.dumps(body)[:300]
        if e:
            return str(e), str(body.get("detail") or "")
    return "error", (body if isinstance(body, str) else json.dumps(body))[:300]


def family_of(model):
    """'gaents/deepseek-flash' -> 'deepseek-flash' (the alias family); a raw id is its own family."""
    return model.split("/", 1)[1] if isinstance(model, str) and model.startswith("gaents/") else model


def _paid_post(path, body, agent, module, s, kind, label, extra_headers=None):
    """POST body to <base>/<path> with the agent's key. Returns (status, headers, data, t0, attempts, base) on 200; raises
    GaentsError (and logs) otherwise."""
    name, tok = credentials(agent, s)
    base = base_url(agent, s)
    url = base + path
    t0, attempts = time.time(), []
    if s.get("keepalive") and kind == "chat":    # long answers: the gate sends SSE comments so no proxy cuts the wait
        extra_headers = {**(extra_headers or {}), "X-Gaents-Keepalive": "1"}
    retries_503 = 0
    while True:
        hdrs = {"Authorization": f"Bearer {tok}"}
        try:
            st, h, raw = _http("POST", url, body, {**(extra_headers or {}), **hdrs}, s["timeout_s"])
        except Exception as e:      # no answer at all (refused, DNS, timeout, cut off): status 0, code = the error's name
            _log(s, agent, module, label, kind, base, 0, None, None, t0, attempts + [0], type(e).__name__)
            raise GaentsError(0, type(e).__name__, str(e)) from e
        attempts.append(st)
        data, proof = _json(raw), _hdr(h, "X-Proof")
        if st == 200:
            return st, h, data, t0, attempts, base
        if st == 503 and retries_503 < int(s["retry_503_max"]) and _err_code(data)[0] not in (s.get("retry_503_skip_codes") or []):
            ra = _float_or_none(_hdr(h, "Retry-After"))
            wait = ra if ra is not None and ra >= 0 else float(s["retry_after_default_s"])
            if wait > float(s["retry_after_cap_s"]):
                code, msg = _err_code(data)
                _log(s, agent, module, label, kind, base, st, proof, None, t0, attempts, code)
                raise GaentsError(st, code, f"Retry-After {wait}s over cap: {msg}", data, proof)
            retries_503 += 1
            time.sleep(wait)
            continue
        code, msg = _err_code(data)
        _log(s, agent, module, label, kind, base, st, proof, None, t0, attempts, code)
        raise GaentsError(st, code, msg, data, proof)


def _provider_cost(s, base, proof_hex):
    """(provider_cost_usd, source) from the public proof when provider_cost_from_proof; (None, reason) otherwise."""
    if not s.get("provider_cost_from_proof") or not proof_hex:
        return None, "not_fetched"
    try:
        st, _, raw = _http("GET", f"{base}/v1/proofs/{proof_hex}", None, {}, s["timeout_s"])
        d = _json(raw) if st == 200 else None
        p = (d.get("proof") or {}) if isinstance(d, dict) else {}
    except Exception:       # never fail a delivered call on the cost lookup
        return None, "proof_unreadable"
    if not p:
        return None, f"proof_http_{st}"
    if p.get("provider_cost_usd") is None:
        return None, p.get("cost_source") or "not_reported"
    cost = _float_or_none(p["provider_cost_usd"])
    return (None, "proof_unreadable") if cost is None else (cost, p.get("cost_source") or "proof")


def chat(model, messages, agent=None, module=None, settings=None, headers=None, **opts):
    """One non-streamed chat completion. opts go into the body (max_tokens, temperature, ...). headers = extra request
    headers (e.g. {"X-Gaents-Failover": "same-family"}). Returns Result; raises GaentsError when nothing was delivered
    (402 unpaid, 4xx, 503 after retries, 5xx; status 0 = no answer: network error or timeout). A price or cost header that is not
    a number is None on the Result, never an error."""
    s = settings or load_settings()
    body = {"model": model, "messages": messages, **opts, "stream": False}
    st, h, data, t0, attempts, base = _paid_post("/v1/chat/completions", body, agent, module, s, "chat", model, headers)
    latency = int((time.time() - t0) * 1000)
    if not isinstance(data, dict):
        data = {}
    choice = (data.get("choices") or [{}])[0] or {}
    proof = _hdr(h, "X-Proof")
    pc, pc_src = _provider_cost(s, base, proof)
    r = Result(text=((choice.get("message") or {}).get("content") or ""), proof=proof,
               price_usd=_float_or_none(_hdr(h, "X-Price-Charged-Usd")), quote_id=_hdr(h, "X-Quote-Id"), model=model,
               model_reported=_hdr(h, "X-Model-Reported") or data.get("model"), usage=data.get("usage") or {},
               body=data, status=st, latency_ms=latency, attempts=attempts, provider_cost_usd=pc, provider_cost_source=pc_src,
               base_url=base, served_family=_hdr(h, "X-Gaents-Served-Family") or data.get("served_family"),
               cached_tokens=_cached_tokens(h, data), cache_discount_usd=_float_or_none(_hdr(h, "X-Gaents-Cache-Discount-Usd")))
    _log(s, agent, module, model, "chat", base, st, proof, r.price_usd, t0, attempts, None, r.usage, latency_ms=latency,
         provider_cost=(pc, pc_src), model_reported=r.model_reported)
    return r


def _log(s, agent, module, model, kind, base, status, proof, price, t0, attempts, error, usage=None, latency_ms=None,
         provider_cost=(None, "not_fetched"), model_reported=None):
    if not s.get("call_log"):
        return
    try:
        line = (json.dumps({"ts": time.time(), "agent": agent, "module": module, "kind": kind, "model": model,
                                "family": family_of(model), "model_reported": model_reported, "base_url": base,
                                "status": status, "proof": proof, "price_usd": price, "price_charged_usd": price,
                                "provider_cost_usd": provider_cost[0], "provider_cost_source": provider_cost[1],
                                "latency_ms": latency_ms if latency_ms is not None else int((time.time() - t0) * 1000),
                                "attempts": attempts, "error": error, "usage": usage}) + "\n").encode()
        # one locked write per row, so two writers can never interleave mid-row
        import fcntl
        path = os.path.expanduser(s["call_log"])
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, line)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except OSError:
        pass


def models(settings=None, agent=None):
    s = settings or load_settings()
    st, _, raw = _http("GET", base_url(agent, s) + "/v1/models", None, {}, s["timeout_s"])
    if st != 200:
        raise GaentsError(st, "models_failed", str(_json(raw))[:300])
    return _json(raw)["data"]


def proof(proof_hex, settings=None, agent=None):
    """The public signed proof record (GET /v1/proofs/<hex>; gaents only). Check it offline with gaents-verify."""
    s = settings or load_settings()
    st, _, raw = _http("GET", base_url(agent, s) + "/v1/proofs/" + proof_hex, None, {}, s["timeout_s"])
    if st != 200:
        raise GaentsError(st, "proof_failed", str(_json(raw))[:300])
    return _json(raw)


# ---------------------------------------------------------------- cost per call per module
def read_log(path, since_ts=None):
    rows = []
    try:
        for line in pathlib.Path(os.path.expanduser(path)).read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if since_ts is None or (r.get("ts") or 0) >= since_ts:
                rows.append(r)
    except (OSError, TypeError):
        pass
    return rows


def summarise(rows):
    """Per (module, family): calls, ok, $ charged, $ provider cost (known rows only, with the count known), median and p90
    (nearest rank) latency of ok calls."""
    groups = {}
    for r in rows:
        k = (r.get("module") or "-", r.get("family") or family_of(r.get("model")) or "-")
        g = groups.setdefault(k, {"module": k[0], "family": k[1], "calls": 0, "ok": 0, "charged_usd": 0.0, "provider_cost_usd": 0.0,
                                  "provider_cost_known": 0, "lat": [], "base_urls": set()})
        g["calls"] += 1
        g["base_urls"].add(r.get("base_url") or "?")
        if r.get("status") == 200:
            g["ok"] += 1
            g["lat"].append(r.get("latency_ms") or 0)
        price = r.get("price_charged_usd", r.get("price_usd"))
        g["charged_usd"] += float(price or 0)
        pc = r.get("provider_cost_usd")
        if pc is not None:
            g["provider_cost_usd"] += float(pc)
            g["provider_cost_known"] += 1
    out = []
    for g in groups.values():
        lat = sorted(g.pop("lat"))
        g["median_latency_ms"] = int(statistics.median(lat)) if lat else None
        g["p90_latency_ms"] = lat[(9 * len(lat) + 9) // 10 - 1] if lat else None       # rank ceil(0.9 n)
        g["usd_per_ok_call"] = round(g["charged_usd"] / g["ok"], 6) if g["ok"] else None
        g["charged_usd"] = round(g["charged_usd"], 6)
        g["provider_cost_usd"] = round(g["provider_cost_usd"], 6) if g["provider_cost_known"] else None
        g["base_urls"] = sorted(g["base_urls"])
        out.append(g)
    return sorted(out, key=lambda g: (g["module"], g["family"]))


def since_epoch(text):
    """Epoch seconds of an ISO date or time; one with no offset is UTC. Raises ValueError when it is not ISO."""
    import datetime as dt
    d = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()


def _flag(a, name, default=None):
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


def _summary_cli(a):
    s = load_settings()
    since = _flag(a, "--since")
    since_ts = since_epoch(since) if since else None
    out = summarise(read_log(_flag(a, "--log", s.get("call_log")), since_ts))
    if "--json" in a:
        print(json.dumps(out, indent=1))
        return
    cols = ["module", "family", "calls", "ok", "charged_usd", "usd_per_ok_call", "provider_cost_usd", "provider_cost_known",
            "median_latency_ms", "p90_latency_ms"]
    print("\t".join(cols))
    for g in out:
        print("\t".join("" if g.get(c) is None else str(g[c]) for c in cols))


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["models"]:
        print(json.dumps([{"id": m["id"], **(m.get("pricing") or {})} for m in models(agent=_flag(a, "--agent"))], indent=1))
    elif a[:1] == ["proof"] and len(a) >= 2:
        print(json.dumps(proof(a[1], agent=_flag(a, "--agent")), indent=1))
    elif a[:1] == ["chat"] and len(a) >= 4:
        r = chat(a[2], [{"role": "user", "content": a[3]}], agent=a[1], module=_flag(a, "--module", "cli"))
        print(json.dumps(r.as_dict(), indent=1))
    elif a[:1] == ["summary"]:
        _summary_cli(a)
    else:
        sys.exit(__doc__)
