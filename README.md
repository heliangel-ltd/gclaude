# gclaude

`gclaude` runs your `claude -p` scripts unchanged and lets one settings file send each call site to your Claude subscription, the [gaents](https://gaents.com) gateway or any OpenAI-compatible endpoint.

| claim | n | checked | how to check |
|---|---|---|---|
| Offline test suite passes (fake `claude`, fake gateway on loopback) | 110 tests | 2026-12-24, Python 3.10-3.13, Linux | `python3 -m pytest -q` |
| Sends nothing home: the only network code is one function (`gaents._http`), called only for the endpoint you set | 4 call sites in the code | 2026-12-24 | `python3 -m pytest -q tests/test_no_phone_home.py && grep -n '= _http(' gaents.py` |
| Agentic calls (tools, MCP, `--resume`, stream-json, unknown flags) always run on the real `claude` | 4 tests | 2026-12-24 | `python3 -m pytest -q -k "agentic or unknown_flag"` |
| Your key is never sent on to a redirect target: a 301/302/303/307/308 from the endpoint is refused | 2 tests, 5 status codes | 2026-12-24 | `python3 -m pytest -q tests/test_redirect.py` |
| The installer installs nothing when a checksum does not match | 2 tests | 2026-12-24 | `python3 -m pytest -q tests/test_install.py -k "checksum or missing_from_sums"` |
| `gaents/grok` is a model id on the default endpoint | 1 listing | 2026-12-23 21:30Z | `curl -s https://api.gaents.com/v1/models \| grep -o '"gaents/grok"'` |

With no settings file every call goes to the real `claude`, so installing it changes nothing until you opt a call site in.
Anything agentic (tools, `--allowedTools`, MCP servers, `--permission-mode`, `--resume`, stream-json, unknown flags) always
runs on the real `claude`, unchanged.

## Reproduce in 3 commands

```
git clone https://github.com/heliangel-ltd/gclaude && cd gclaude
python3 -m pip install pytest
python3 -m pytest -q
```

## Send one call site to Grok: one line of config

Save as `gclaude.json`:

```
{"sites": {"summarise:*": {"route": "gaents:gaents/grok"}}}
```

```
export GCLAUDE_SETTINGS=$PWD/gclaude.json GAENTS_API_KEY=...       # your gaents key
GCLAUDE_CALL_SITE=summarise:notes gclaude -p --tools "" "Summarise:" < notes.txt
GCLAUDE_CALL_SITE=summarise:notes gclaude --gclaude-explain -p --tools "" q   # prints route "gaents", alias "gaents/grok"; makes no call
```

Any model id the endpoint lists works the same way (`curl -s https://api.gaents.com/v1/models`), for example
`gaents/nemotron-super`.

## What goes over the network

gclaude has no telemetry, no update check and no analytics. Everything it sends:

| when | request | to |
|---|---|---|
| a call site routed to a gateway (`gaents:*`, `auto` fallback, `auto-reverse`, `ensemble` arms) | `POST <base>/v1/chat/completions` with your prompt, `Authorization: Bearer $GAENTS_API_KEY`, and optional `X-Gaents-*` headers (call site name unless `send_call_site_header: false`, failover, priority, `GCLAUDE_USER`/`GCLAUDE_SESSION` if you set them) | `GAENTS_BASE_URL` (default `https://api.gaents.com`) |
| `provider_cost_from_proof: true` (off in the example) | `GET <base>/v1/proofs/<id>` | the same base URL |
| you run `python3 gaents.py models` or `gaents.py proof <id>` | `GET <base>/v1/models`, `GET <base>/v1/proofs/<id>` | the same base URL |
| `subscription` route | runs the real `claude` binary, which talks to Anthropic as it always does | (claude's own traffic) |
| `cli:<tool>` route | runs the CLI you configured (`gemini`, `codex`, `grok`, ...) | (that CLI's own traffic) |
| `install.sh` | downloads the release files and `SHA256SUMS` | `github.com`, `raw.githubusercontent.com` |

Redirects are never followed: a 3xx from the endpoint is an error (`redirect_refused`), so the key and the prompt go only to
the base URL you set.

Logs (`~/.gclaude/calls.jsonl`, the optional cache) stay on your machine. `tests/test_no_phone_home.py` fails if a
network module or a new request appears in the code.

## Install

```
curl -fsSL https://raw.githubusercontent.com/heliangel-ltd/gclaude/main/install.sh | sh
gclaude --version
```

The installer fetches `gclaude`, `gaents.py` and `gclaude.example.json` at a release tag, checks each file against the
release's `SHA256SUMS` (any mismatch: exit 1, nothing installed) and puts them in `~/.local/bin`. It never touches your
`gclaude.json`, uses no sudo, and running it again updates. Pin a version or change the prefix with
`GCLAUDE_VERSION=v0.2.3` or `GCLAUDE_PREFIX=/opt/gclaude`.

Needs `curl`, Python 3.10+ (standard library only) and the `claude` CLI on PATH (or `GCLAUDE_REAL_CLAUDE`).

## Example

```
cp ~/.local/bin/gclaude.example.json ~/.local/bin/gclaude.json
export GAENTS_API_KEY=...                       # your gaents key
GCLAUDE_CALL_SITE=example-gateway:summary \
  gclaude -p --model haiku --output-format json --tools "" "Summarise:" < notes.txt

gclaude --gclaude-explain -p --model haiku --tools "" q   # show where the call would go; makes no call
gclaude --gclaude-summary --since 2026-12-01              # calls, ok, USD and latency per call site and route
```

Routes per call site: `subscription` (default), `gaents:<model>` / `gaents:same`, `auto` (subscription first, gateway on
a usage limit), `auto-reverse` (gateway first, subscription on a refusal), `cli:<tool>`, `ensemble`. Every setting is
described in `gclaude.example.json`; keys starting with `_` are comments.

| env var | meaning |
|---|---|
| `GAENTS_API_KEY` | API key, sent as `Authorization: Bearer <key>` |
| `GAENTS_BASE_URL` | default `https://api.gaents.com`; any OpenAI-compatible base URL works |
| `GCLAUDE_SETTINGS` | settings file (default `gclaude.json` beside the script) |
| `GCLAUDE_CALL_SITE` | names the call site (else `--call-site X`, else the calling script's path) |
| `GCLAUDE_REAL_CLAUDE` | path of the real `claude` |

Set `send_call_site_header: false` to keep call-site names off the wire.

## Errors and next steps

| you see | meaning | next step |
|---|---|---|
| `no_key` | `GAENTS_API_KEY` (or the account's `key_env`) is not set | export the key |
| `bad_api_key` (401) | the gateway does not know the key | check the key; get a new one at gaents.com |
| `insufficient_balance` (402) | the account has no balance for this call | top up, or let `auto-reverse` / `on_refusal: subscription` fall back |
| `no_cash` (503) | this account may only use no-cost capacity, and none could serve the call | retry later, or pick another model |
| `account_cap` (429), exit 75 | your per-user spend cap was reached | wait for the cap window, or raise the cap; no other paid route is tried |
| `capacity`, `all_routes_failed` (503) | nothing could serve the model right now | retry later, or use a `failover: same-family` / `any` setting |
| `stopped`, `provider_stopped` (503) | the service has paused paid calls for this model | pick another model, or retry later |
| `state file ... is not readable JSON` (stderr) | today's cash totals are unknown, so sites with a `daily_cash_cap_usd` take no paid route | repair or delete the file (deleting it resets today's totals) |
| a stop file exists | one of your `stop_files` is present: no paid route runs | remove the file when you want paid calls again |

The meter log (`meter_log`, default `~/.gclaude/calls.jsonl`) has one line per call with the route asked and taken and why.

## Verify a call

Every gateway call returns a proof id (`X-Proof`; `proof` in the meter row). Fetch the signed record and check it
offline with [gaents-verify](https://github.com/heliangel-ltd/gaents-verify):

```
python3 ~/.local/bin/gaents.py proof <proof id> > proof.json
gaents-verify proof proof.json
```

## Tests

```
python3 -m pytest -q
```

Offline: a fake `claude` and a fake gateway on the loopback interface stand in for the real ones. The installer tests run
`install.sh` (under sh, dash and bash where present) against a `file://` mirror.

## Licence

MIT. Copyright (c) 2026 HELIANGEL LTD. See `LICENSE`.
