---
name: aicore
description: >
  Mandatory usage guide for the `aicore` package — read it BEFORE writing or
  changing any code that uses aicore. Covers: resolving LLM model config + live
  API key (get_model_config); the mandatory shared GET /health endpoint;
  @ai_history audit tracking and the step-wise input/output + per-call cost
  structure for AI (LLM) endpoints; database access ONLY through the DB Access
  API (query/execute/custom_query/custom_execute — never a direct database
  connection, no Oracle Instant Client); error handling, migration steps, the
  PR review checklist and a FULL-PROJECT AUDIT procedure (§14). Use when
  adding/changing an LLM endpoint (Gemini/Ollama) in a FastAPI app, replacing
  hardcoded model config/keys, adding AI request history, running DB queries,
  or reviewing / adopting / checking a project against aicore standards — in
  which case audit the whole project and report every conflict before fixing.
---

# aicore — usage guide & app rules

`aicore` is the shared Python library for AICORE apps. It gives every app:

1. **`get_model_config(purpose)`** — the ONE configured LLM (model, provider, URL, params) **plus the live paid API key**.
2. **`@ai_history`** — one audit row per AI endpoint call (`PROCESSING → COMPLETED | ERROR`) in the audit-history table.
3. **`add_health_endpoint`** — the **mandatory** shared `GET /health`.
4. **DB Access API client** — `query / execute / custom_query / custom_execute`. **The only way an app touches a database.**

**MUST / MUST NOT** below are mandatory (reviewers reject the app without
them); **SHOULD** is a strong default. Read this whole file before writing
code that uses aicore.

> **Status of enforcement.** The library *enforces* (HTTP 400 + `ERROR` row):
> `task_type` present, the 5 audit fields, and the **strict return structure**
> (§6): exactly `{"input": {"request", "steps"}, "output": {"cost", "steps"}}`,
> nothing else at those levels, steps numbered `1..N` and matching 1:1 between
> input and output. It does **not** (yet) check what is *inside* a step beyond
> `step` + `input`/`output`, nor that `cost` numbers add up (§7) — those are
> the app's responsibility; treat them as mandatory anyway.
>
> **Asked to use this skill on a project?** Run the full-project audit in
> **§14** first and report — don't just fix the one thing mentioned.

---

## 1. Setup

```bash
pip install git+https://github.com/SKMCHRC/aicore.git      # `requests` comes with it
pip install fastapi                                        # your web framework, if not already
```

`.env` at the project root (or point `LIB_AI_ENV_FILE` at it). Real environment variables win over the file.

```env
# --- REQUIRED: missing any → RequiredEnvMissingError (add_health_endpoint at startup, and every DB call)
APP_ID=13                               # YOUR registry app id (integer)
DB_ACCESS_KEY=<your-access-key>         # per-application key — SECRET, never commit
DB_CONFIG_PASSWORD=<config-password>    # decrypts the central endpoint config — SECRET, never commit
LOCATION_ID=1                           # app's location id; endpoints there are tried first (1 == 001)
APP_ENV=live                            # dev | qa | live: only endpoints with this "environment" are used
# DB_API_URL is NOT used: the API endpoint always comes from the encrypted config

# --- OPTIONAL
# GITHUB_CONFIGURATION_URL=<other config location>   default: https://raw.githubusercontent.com/pydashninja/configuration/main/db_access_conf.json
# DB_CONFIG_PROXY=http://<proxy>:<port>   GitHub download only; not set → the machine's proxy settings
# DB_CONFIG_GITHUB_TOKEN=<read-only token, faster updates>   DB_API_CA_BUNDLE=<internal CA .crt>
# DB_API_TIMEOUT=200  DB_API_RETRIES=4
# dev only: TRACKING_ENABLED=false     (NEVER in production)
```

That is all an app needs. **No Oracle credentials, no Instant Client** (§8).

Verify:
```bash
python -m aicore GENERATE_MDT       # resolves model config + live key; non-zero exit = data/env problem
```

Import style — one line covers everything:
```python
from aicore import (get_model_config, ai_history, add_health_endpoint,
                    query, execute, custom_query, custom_execute, DbApiError)
```
Don't import internals (`_Record`, `_hist_*`, `aicore.db`).

---

## 2. Mandatory checklist (copy into every PR)

- [ ] **Model config via `get_model_config(purpose)`** — no hardcoded model names, keys, URLs, temperatures. Called per request, never cached at import.
- [ ] **`GET /health` wired** with `add_health_endpoint(app)` — it probes exactly the URLs `APP_ID` uses, from the DB (§4). App has no base path → `prefix="/api/v1/{app_name}"`.
- [ ] **Every AI endpoint** is `@route` → `@ai_history(task_type)` → function (§5).
- [ ] **Audit fields** `mrno, requested_by, org_id, zon_id, loc_id` reach every AI endpoint (§5.3).
- [ ] **AI endpoints only (`@ai_history`):** return **exactly** `{"input": {"request","steps"}, "output": {"cost","steps"}}` — no other keys, one numbered entry per step (§6, enforced). Non-AI endpoints: no required shape.
- [ ] **Cost recorded** for every Gemini (paid) call in an AI endpoint; Ollama recorded as `0` (§7).
- [ ] **No direct database connection** — no `oracledb`, no Instant Client, no DB credentials; all data access through `query()/execute()` (§8).
- [ ] **No Oracle Instant Client folder and no Oracle layers in the Dockerfile** (§8.3).
- [ ] **No secrets** in input/output/logs (§9).
- [ ] `TRACKING_ENABLED` is **not** `false` in production.
- [ ] Tested: missing-field request → 400; good request → `PROCESSING → COMPLETED` row; LLM host down → `/health` 503.

---

## 3. `get_model_config(purpose)`

```python
cfg = get_model_config(purpose="GENERATE_MDT")   # app id = APP_ID from .env
```

| key | meaning |
|---|---|
| `app_name`, `app_id`, `purpose`, `label` | identity ("app / purpose") |
| `model_id`, `model_name`, `model_type` | the LLM (e.g. `llama3.1`, `gemini-2.5-flash`) |
| `provider_id`, `provider` | `OLLAMA` / `GEMINI` / … |
| `url` | Ollama base URL (None for GEMINI) |
| `temperature`, `seed`, `max_retries`, `keep_alive`, `context_size`, `num_predict` | inference params |
| `active`, `remarks` | registry metadata |
| `is_ollama`, `is_gemini` | convenience booleans |
| `api_key` | **the LIVE PAID+active API key** (None if provider has none yet) |
| `api_key_meta` | `{llm_api_id, email_id, api_type, max_hit, api_key:"***"}` |

Rules:
- Call it **per request / per step** (one cheap API call) — never cache keys at import time; keys rotate.
- One `purpose` per endpoint purpose (`ASK_QA` vs `SUMMARIZE`) — don't reuse one purpose for different models.
- Handle `ModelLookupError`, `AppNotRegisteredError`, `AmbiguousModelError` at the API layer — they are platform data problems: surface **503**, not 500.
- Never log `cfg["api_key"]`; log `cfg["api_key_meta"]` (redacted) instead.

Calling the model with the resolved config:
```python
if cfg["is_ollama"]:
    resp = httpx.post(f"{cfg['url']}/api/generate",
                      json={"model": cfg["model_name"], "prompt": prompt, "stream": False,
                            "options": {"temperature": cfg["temperature"]}})
elif cfg["is_gemini"]:
    resp = httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{cfg['model_name']}:generateContent",
        headers={"x-goog-api-key": cfg["api_key"]},
        json={"contents": [{"parts": [{"text": prompt}]}]})
```

---

## 4. Health check — every app, no exceptions

```python
from aicore import add_health_endpoint

app = FastAPI()
add_health_endpoint(app)     # app id from APP_ID in .env — nothing else to configure
# mounted under a base path (slashes are normalised):
add_health_endpoint(app, prefix="/api/v1/app")   # → GET /api/v1/app/health
# router style: app.include_router(health_router(prefix="/api/v1/app"))
```

Default mount is `GET /health`. `prefix=` (also on `health_router`) puts it under your app's base path; `path=` changes the last segment.

**Which prefix? (rule)**
- If the app **already serves everything under a base path** (FastAPI `root_path`, `APIRouter(prefix=...)`, `include_router(..., prefix=...)`, or a reverse proxy that strips/adds one), mount `/health` under that **same** base path so it sits next to the app's other routes.
- If the app has **no prefix at all**, you **MUST** pass one: `add_health_endpoint(app, prefix="/api/v1/{app_name}")` → `GET /api/v1/{app_name}/health`, where `{app_name}` is the app's registered name in AICORE (the `app_name` returned by `get_model_config`), e.g. `prefix="/api/v1/medical-transcription"`. A bare root `/health` is not acceptable for an unprefixed app, because several apps share one host/gateway and their health URLs would collide.

Rules:

1. **MUST** exist on every app, even if the app has no AI endpoint yet 
2. **What is probed is automatic:** exactly the URLs of the ACTIVE models of the app's ACTIVE tasks (saved query `aicore_app_provider_urls`, param `app_id`). Add a model to your app in the registry and `/health` covers it — no code change. Models without a URL are ignored; if the app has no URL at all, `/health` just answers `healthy`.
3. **MUST** use the library's endpoint. Don't hand-roll `/health`, don't wrap it in `@ai_history`, don't require the audit fields on it.
4. **MUST** return **503** when any probed URL is unreachable, or when the lookup itself fails (verify by pointing the URL at a dead host). Overall `healthy` ⇔ app up **and** every probed URL reachable.
5. What it proves: *this server can reach the LLM host* (any HTTP status = reachable). It does **not** validate keys, quotas, or model availability — don't treat green as "AI works". Use `get_model_config` + a real call in your own tests for that.
6. The app id comes from `APP_ID` in `.env`; if it is missing, `add_health_endpoint` raises `AppIdMissingError` at startup. **Only the URL list (from the DB) is cached — once per process:** the DB API is hit a single time, on the first `/health` call; after that the URLs come from memory until the app restarts (so after changing a model URL in the registry, restart the app). A failed lookup is not cached and is retried on the next call. The reachability probes are **never** cached — every `/health` call probes live. There is **no DB check** in `/health` — the DB Access API app has its own health mechanism.

Response shape (fixed — monitors parse it):

```jsonc
// 200
{"status":"healthy","checks":{"app":{"status":"ok"},
  "llm":[{"provider":"ollama","url":"http://<ollama-host>:11434","reachable":true,"http_status":200,"latency_ms":12}]}}   // "llm":[] = nothing to check
// 503
{"status":"unhealthy","checks":{"llm":[{"provider":"ollama","reachable":false,"detail":"URLError: ..."}]}}
```

---

## 5. `@ai_history` — where and how

### 5.1 What it is for
One audit row in the audit-history table **per endpoint call**
(not per LLM call): `PROCESSING → COMPLETED | ERROR`, with `INPUT_JSON` and
`OUTPUT_JSON`.

### 5.2 Where to use it
| Use on | Don't use on |
|---|---|
| Every HTTP endpoint that calls an LLM (Gemini / Ollama / any provider) or produces an AI result | `/health` |
| Sync or async handlers | Helpers, utilities, background functions with no request (they fail the audit-field check — by design) |
| Endpoints that chain several LLM calls (still **one** decorator, steps inside) | Each inner LLM call (never decorate per step) |

### 5.3 Placement and arguments
```python
@app.post("/summarize")                                        # 1. route (outermost)
@ai_history(task_type="SUMMARIZE_NOTE")                       # 2. aicore
async def summarize(req: Req, request: Request):               # 3. handler
    ...
```
- `app_id` — optional: defaults to `APP_ID` in `.env` (missing → `AppIdMissingError` at import). Pass it explicitly only to override.
- `task_type` — **non-empty, stable, UPPER_SNAKE, unique per endpoint purpose**. Empty → `ValueError` at import. Never build it dynamically from user input.
- Pass `request: Request` in the signature so headers/query are visible.
- **Audit fields (no opt-out):** `mrno, requested_by, org_id, zon_id, loc_id` must arrive via Form, JSON body, query, or headers `x-mr-no / x-user / x-org / x-zon / x-loc`. Missing → HTTP 400 listing them, handler never runs, an `ERROR` row is written.

### 5.5 Streaming responses are NOT supported (yet)

`@ai_history` **cannot be used on a streaming endpoint for now** — streaming support will be added to `aicore` later. This covers `StreamingResponse`, SSE / `EventSourceResponse`, and handlers that are (async) generators (`yield`). The library refuses them loudly:
- handler is a generator function → `ValueError` at import time;
- handler returns a stream → automatic **HTTP 400** with the message "`@ai_history` does NOT support streaming responses (yet)" + an `ERROR` row.

**What to tell the user / what to do:** an LLM endpoint must stay audited, so the default fix is to **make it non-streaming** — collect the full model output, then return the normal strict `{"input", "output"}` shape (§6). Removing `@ai_history` from a streaming LLM route is a deviation (its calls are then NOT audited): only with the platform owner's explicit approval, and the audit report must list it as an accepted exception. Don't work around it (e.g. wrapping the stream in a fake dict, or `TRACKING_ENABLED=false`).

### 5.4 Don'ts
- **Never** catch `AiHistoryFormatError` / `AIHistoryContextError` to "make it work". A contract breach is a bug in the endpoint.
- **Never** `TRACKING_ENABLED=false` in production.
- Don't touch library internals (`_Record`, `_hist_*`).
- Tracking-DB failures are swallowed by the library; they will not break your endpoint — but also won't tell you. Watch logger `aicore.history`.

---

## 6. Return structure — step-wise input and output

> **Scope: AI endpoints only.** This structure (and the cost rules in §7)
> applies **only to endpoints decorated with `@ai_history`** — i.e. endpoints
> that make LLM calls. For every other endpoint (CRUD, lookups, uploads,
> `/health`, internal utilities) there is **no required input/output shape**;
> return whatever the client needs. Don't add `steps`/`cost` to them and
> don't decorate them with `@ai_history` just to get a history row.

An `@ai_history` handler returns:

```python
return {
    "input":  {"request": {...}, "steps": [...]},   # what went IN, step by step
    "output": {"cost": {...},    "steps": [...]},   # what came OUT, step by step, plus cost
}
```

**Enforced by the library (HTTP 400 listing every problem, row written `ERROR`):**
- The return is a dict with **only** `input` and `output` — **no other top-level key** (no `summary`, `status`, `message`, …). The client reads its result from `output.steps[...]`.
- `input` is a dict with **only** `request` (a dict) and `steps`; `output` is a dict with **only** `cost` (a dict) and `steps`.
- `steps` is a **non-empty list of dicts**; each has an integer `step` numbered `1..N` in order, plus `input` (in `input.steps`) / `output` (in `output.steps`).
- `input.steps` and `output.steps` have the **same length**, and step numbers line up.
- Extra keys **inside a step** (`name`, `type`, `provider`, `model`, `usage`, `cost`, `latency_ms`, `error`, …) are allowed and recommended (§6.2/6.3); they are not checked.

### 6.1 Definitions
- A **step** is one unit of work in the request: an LLM call, or a non-LLM stage (OCR, DB lookup, rule check, parsing).
- Steps are numbered `1..N` in execution order. **`input.steps[i].step` and `output.steps[i].step` must match** — that is how history is read back.
- A single-call endpoint still has exactly **one** step. Never skip the structure because "it's only one call".
- Retries and fallbacks (e.g. Gemini fails → Ollama) are **separate steps** (so a retried paid call is visible and costed).
- Parallel calls: give each its own `step` number (assign in submission order).

### 6.2 `input`

```jsonc
"input": {
  "request": { /* short summary of what the client sent — ids, filenames, flags; NOT the full payload */ },
  "steps": [
    {
      "step": 1,
      "name": "extract_entities",            // stable snake_case
      "type": "llm",                          // "llm" | "tool"
      "provider": "GEMINI",                   // from cfg["provider"]; null for tool
      "model": "gemini-2.5-flash",            // from cfg["model_name"]; null for tool
      "purpose": "EXTRACT_ENTITIES",          // purpose passed to get_model_config
      "params": {"temperature": 0.2},         // inference params actually used
      "input": "<prompt / payload sent to this step>"
    },
    { "step": 2, "name": "summarize", "type": "llm", "provider": "OLLAMA",
      "model": "llama3.1", "purpose": "SUMMARIZE", "params": {"temperature": 0.1},
      "input": "<prompt for step 2, may embed step-1 output>" }
  ]
}
```

### 6.3 `output`

```jsonc
"output": {
  "cost": {                                   // ← keep this key FIRST-ish; see 6.5
    "currency": "USD",
    "total": 0.000412,                        // sum of steps[].cost.amount
    "by_provider": {"GEMINI": 0.000412, "OLLAMA": 0.0},
    "total_tokens": 1830,
    "pricing_as_of": "2026-11-25"
  },
  "steps": [
    {
      "step": 1,
      "name": "extract_entities",
      "type": "llm",
      "status": "ok",                         // "ok" | "error" | "skipped"
      "provider": "GEMINI",
      "model": "gemini-2.5-flash",
      "output": "<what this step produced>",
      "usage": {"input_tokens": 1200, "output_tokens": 180, "thinking_tokens": 40, "total_tokens": 1420},
      "cost": {"currency": "USD", "amount": 0.000412, "billable": true},
      "latency_ms": 840,
      "error": null
    },
    {
      "step": 2, "name": "summarize", "type": "llm", "status": "ok",
      "provider": "OLLAMA", "model": "llama3.1", "output": "<...>",
      "usage": {"input_tokens": 300, "output_tokens": 110, "thinking_tokens": 0, "total_tokens": 410},
      "cost": {"currency": "USD", "amount": 0.0, "billable": false},
      "latency_ms": 2100, "error": null
    }
  ]
}
```

Per-step output fields:

| field | rule |
|---|---|
| `step`, `name`, `type`, `status` | always |
| `provider`, `model` | always for `llm`; `null` for `tool` |
| `output` | the step's result (or `null` on error) |
| `usage` | always for `llm` (tokens as reported by the provider); omit or zeros for `tool` |
| `cost` | always for `llm` (§7); `{"amount": 0.0, "billable": false}` for `tool` |
| `latency_ms` | always |
| `error` | `null` on ok; `{"type","message"}` on error. Never include stack traces or keys |

### 6.4 Chained steps
Step N's `input` stores exactly what was sent to the model in step N (including
anything derived from step N-1). Don't store only the "original" input and
infer the rest — an auditor must be able to replay each step from `input.steps[N]`.

### 6.5 Size limits (this bites!)
- Each of `INPUT_JSON` / `OUTPUT_JSON` is capped at **15,000 characters** and
  **truncated mid-string** (the JSON is then no longer parseable) — keys are
  serialized **sorted alphabetically**, so what sorts last gets cut first.
- Therefore: put totals under **`cost`** (sorts before `steps`), and keep per-step
  `input`/`output` compact. For large documents/images/audio store a reference
  (id, filename, size, sha256) or a short preview (first ~500 chars) instead of the
  full body. **Never lose the cost data to truncation.**
- Fields with names such as `token`, `api_key`, `secret`, `password`, `authorization` are masked to `"***"` — keep token *counts* in `*_tokens` keys (e.g. `input_tokens`), not a bare `token` key.

### 6.6 Failures
- **A step fails but the request continues** (fallback, partial result): record the step with `status:"error"` + `error`, keep going, return normally. Failed paid calls that were still billed keep their `usage`/`cost`.
- **The request fails entirely**: raise (e.g. `HTTPException`). The library then writes `ERROR` with only `{"error", "exception"}` — **the step trail and cost of calls already made are lost from history**. If cost accountability matters for failed requests, catch at the endpoint boundary, return the normal strict shape *with* the steps — mark the failure **inside** it (the failed step gets `status:"error"` + `error`; put any request-level flag inside the free-form `cost` dict, e.g. `"cost": {..., "failed": true}`) — and set a 4xx/5xx on the HTTP response yourself. Don't add a `failed` key next to `cost`/`steps`: extra keys in `output` are rejected (§6). (Library limitation; a helper is planned.)

---

## 7. Cost — every paid call

### 7.1 Rules
1. **Every Gemini call MUST carry `usage` + `cost`** in its output step. This includes retries, fallbacks, and failed-but-billed calls.
2. **Ollama is free**: `cost = {"amount": 0.0, "billable": false}`. Still record `usage` (token counts) and `latency_ms`.
3. Any other paid provider added later follows the Gemini rule; only self-hosted/local models are `billable:false`.
4. Cost is computed **from the provider's reported usage**, never estimated from prompt length when real counts exist.
5. `output.cost.total` MUST equal the sum of `steps[].cost.amount`. Currency is `USD`. Use full precision (don't round to cents — a request costs fractions of a cent).
6. Pricing lives in **one place per app** (a `pricing.py` constant table with `pricing_as_of`), **not** inline in endpoints. When Google changes prices, update that one table. **Verify the numbers against Google's current price list; the ones below are illustrative.**

### 7.2 Where the token counts come from
| Provider | Response field → `usage` |
|---|---|
| Gemini | `usageMetadata.promptTokenCount` → `input_tokens`; `candidatesTokenCount` → `output_tokens`; `thoughtsTokenCount` → `thinking_tokens`; `totalTokenCount` → `total_tokens` |
| Ollama | `prompt_eval_count` → `input_tokens`; `eval_count` → `output_tokens`; thinking = 0 |

Gemini bills **thinking tokens at the output rate** — include them in cost. Audio/image input may price differently from text; price per modality if the model's table distinguishes it.

### 7.3 Reference helper (put in your app's `pricing.py`)

```python
from datetime import date

PRICING_AS_OF = "2026-11-25"          # update whenever the table is re-verified
# USD per 1,000,000 tokens — ILLUSTRATIVE, verify against the provider's price list
GEMINI_PRICES = {
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    # add every model your registry can return for this app
}

def step_cost(provider: str, model: str, usage: dict) -> dict:
    if provider.upper() == "OLLAMA":
        return {"currency": "USD", "amount": 0.0, "billable": False}
    price = GEMINI_PRICES.get(model)
    if price is None:
        # NEVER silently report 0 for a paid model — surface it
        return {"currency": "USD", "amount": None, "billable": True,
                "note": f"no price configured for {model}"}
    out_tokens = usage["output_tokens"] + usage.get("thinking_tokens", 0)
    amount = (usage["input_tokens"] * price["input"] + out_tokens * price["output"]) / 1_000_000
    return {"currency": "USD", "amount": amount, "billable": True}
```

An unknown paid model must produce `amount: null` + a note — **never `0`**, which would look like "free".
Totals skip `null` and set `output.cost.incomplete = true` so it's visible.

---

## 8. Database access — API only, never a direct connection

**Apps MUST NOT connect to any database directly.** All data access goes
through the DB Access API, using the `aicore` client. The API runs **saved,
named queries** that an admin defines on its dashboard; your app sends the
query *name* + parameters over HTTP.

**Two hard rules:**
1. **No database connection of any kind in the app or its config** — remove it completely (code, `.env`, compose/CI/deploy config, Dockerfile). The app's only database path is the aicore functions below.
2. **No raw SQL anywhere in app code**, except SQL text passed to `custom_query` / `custom_execute` (§8.4, only if the admin enabled them on the key). Everything else uses saved queries **by name** via `query()` / `execute()`. Any other SQL string (in a driver call, ORM `text()`, f-string, `.sql` file executed by the app, `cursor.execute(...)`) is a violation.

### 8.1 Forbidden
- `import oracledb` / `cx_Oracle` / SQLAlchemy / `psycopg` / `pyodbc` / any DB driver or ORM in app code; any DSN / connection string / engine / session / pool object.
- Raw SQL outside `custom_query` / `custom_execute` (see rule 2 above).
- `aicore.db` (direct Oracle layer — internal to the library, not for apps).
- `DB_HOST`, `DB_PORT`, `DB_SERVICE_NAME`, `DB_USER`, `DB_PASSWORD` in your `.env` or deployment config. If they're there, delete them.
- `ORACLE_CLIENT_LIB_DIR` and any thick-mode setup.
- Connection pools, `SELECT 1 FROM DUAL` pings, or SQL strings built with f-strings/concatenation.

### 8.2 How to do it

```env
# .env — the ONLY database-related settings an app has (all five REQUIRED)
APP_ID=13
DB_ACCESS_KEY=<your-access-key>
DB_CONFIG_PASSWORD=<config-password>
LOCATION_ID=1
APP_ENV=live
# optional: DB_API_TIMEOUT=200  DB_API_RETRIES=4
```

```python
from aicore import query, execute, DbApiError

# READ — a saved query by NAME + params
rows = query("patient_by_mrno", {"mrno": "1234567"}).dicts()    # list[dict]
row  = query("patient_by_mrno", mrno="1234567").first           # kwargs also work
# result: .columns  .rows  .first  .dicts()  .has_more

# WRITE — returns rows affected (already committed; there is no commit() to call)
n = execute("add_note", {"mrno": "1234567", "note": "Vitals stable"})

# Errors — one exception type
try:
    rows = query("patient_by_mrno", {"mrno": mrno}).dicts()
except DbApiError as e:
    # e.status  e.code  e.message  e.request_id
    ...
```

Rules:
1. **Need a new query?** Ask the admin to create a named saved query on the DB Access API dashboard, then call it by name. Don't ask for DB credentials.
2. **Parameters only** — pass values in the params dict (`:binds` on the server). Never build SQL text from user input.
3. `custom_query(sql, params)` / `custom_execute(sql, params)` work **only if the admin enabled "Custom read" / "Custom write" on your key**. Prefer saved queries — full rules in §8.4.
4. Handle `DbApiError`; branch on `e.code` (`forbidden`, `invalid_request`, `query_timeout`, ...). Log `e.request_id` — it's what the admin needs to trace the call. Map failures to 5xx/503, don't leak raw messages to clients.
5. Retry behaviour is built in: 429/503 are retried with backoff; **writes are never retried after a network error or timeout** (they may have committed). Don't add your own blind retry around `execute`.
6. Large results: check `.has_more` — a query may return a capped page.
7. Don't open a transaction across calls: each API call is its own DB session. Design writes as one saved query per atomic operation (ask the admin for a combined query if you need two statements to succeed together).
8. Model lookups (`get_model_config`) and history (`@ai_history`) already use this API internally — they need **only** the five required settings (`APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV`), nothing else.

### 8.3 Cleanup when migrating an existing app
- [ ] Delete the **Oracle Instant Client directory** from the repo/project (e.g. `instantclient_*`) and any `ORACLE_CLIENT_LIB_DIR` reference.
- [ ] **Dockerfile:** remove every Instant Client step — downloading/unzipping `instantclient-*.zip`, `libaio`, `ldconfig`, `LD_LIBRARY_PATH` / `ORACLE_HOME` / `TNS_ADMIN` env, `COPY instantclient...`. The image needs none of it.
- [ ] Remove DB credentials (`DB_HOST`…`DB_PASSWORD`) from `.env`, compose files, CI secrets and deployment config; add the five required settings (`APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV`).
- [ ] Remove `oracledb` / `cx_Oracle` / ORM + driver imports and pool/connection modules from the app; replace each SQL call with a saved-query call (`query` / `execute`).
- [ ] Remove `tnsnames.ora` / wallet files if present.
- [ ] Network: the app container/host only needs to reach the DB Access API host and the LLM hosts — close any direct route to the Oracle listener (port 1521).
- [ ] **Replace every raw SQL call** with `query("<saved_name>", params)` / `execute("<saved_name>", params)`. If no saved query exists yet, list the SQL you need in your report and ask the admin to create named queries — don't keep the raw SQL "for now". `custom_query` / `custom_execute` only where §8.4 allows.
- [ ] Remove DB connection settings **everywhere**, not just `.env`: `.env.example`, `docker-compose*`, CI/CD variables, Kubernetes/Helm configs, `config.py`/`settings.py` defaults, README setup steps.
- [ ] Verify: `grep -ri "oracledb\|instantclient\|ORACLE_\|DB_HOST\|DB_PASSWORD\|DB_SERVICE_NAME\|cursor(\|\.execute(\|create_engine\|select .* from\|insert into\|update .* set" .` over the app returns nothing (outside the installed `aicore` package and the SQL strings passed to `custom_query`/`custom_execute`).
- [ ] Import check: `query`/`execute` come from **`aicore`** (`from aicore import query, execute`), never from `aicore.db` — the `aicore.db` functions of the same name take raw SQL over a direct connection and are not for apps.

> `aicore` itself currently lists `oracledb` as a dependency, so `pip` still installs it transitively. That's a package detail, not permission to use it: **app code never imports it**, and it never connects anywhere, so no Instant Client is needed.

### 8.4 Custom queries (your own SQL, through the API)

`custom_query` / `custom_execute` send **your SQL text** to the DB Access API,
which runs it on the server. Still no direct DB connection — but it is the
sharpest tool, so it is **opt-in per API key** and the exception, not the default.

| function | what it runs | key needs | returns |
|---|---|---|---|
| `custom_query(sql, params)` | one `SELECT` / `WITH … SELECT` | **Custom read** | `ApiResult` |
| `custom_execute(sql, params)` | one `INSERT` / `UPDATE … WHERE` | **Custom write** + INSERT/UPDATE permission | rows affected (`int`, committed) |

**Rules**
1. **Saved query first.** Use custom SQL only for genuinely ad-hoc/one-off needs (exploration, admin scripts, rarely-used lookups). Anything an app does repeatedly belongs in a named saved query (§8.2): it can be reviewed, tuned and permissioned once.
2. **Always `:binds`. Never format values into the SQL string** (no f-strings, `%`, `+`, `.format`). The SQL text must be a constant in your code; only the params dict varies.
   ```python
   # RIGHT
   custom_query("select id, name from myapp.records where id = :m", {"m": mrno})
   # WRONG — SQL injection
   custom_query(f"select * from myapp.records where id = '{mrno}'")
   ```
3. **One statement per call.** `custom_query` = a single SELECT/WITH. `custom_execute` = a single INSERT or UPDATE with a `WHERE`. **DELETE, MERGE, DDL (CREATE/ALTER/DROP/TRUNCATE) and PL/SQL blocks are refused by the API** — don't try to work around it; ask the admin for a saved query if you need those.
4. **Select only what you need** — name columns and filter by key; no `select *` on big tables, no unbounded scans. The server caps rows: check `result.has_more` and narrow the filter if it's `True`.
5. **Writes:** `custom_execute` returns rows affected. `0` is not an error (the `WHERE` matched nothing) — check it and treat it as "not found" if that matters. Writes are **never auto-retried** on timeout/network error (they may have committed): verify with a read before retrying yourself.
6. Values are sent as JSON (typed) — pass real `int` / `str` / `date` / `None` (NULL), not pre-formatted strings.
7. **Never pass user-supplied SQL** (e.g. an endpoint that takes a `sql` field) — custom SQL is for developers, not end users. Table/column names can't be bound; if they must vary, whitelist them from a fixed dict in code.
8. Errors are `DbApiError` as usual (`forbidden` = your key lacks Custom read/write; `invalid_request` = rejected statement / bad binds; `query_timeout` = too heavy, narrow or ask for a saved query). Log `request_id`.
9. Don't put PHI-heavy result sets into `@ai_history` input/output — store ids/counts (§9).

```python
from aicore import custom_query, custom_execute, DbApiError

try:
    res = custom_query(
        "select id, name from myapp.records where org_id = :o and status = :s",
        {"o": 5, "s": "ACTIVE"})
    patients = res.dicts()                      # list[dict]
    if res.has_more:
        ...                                     # result was cut by the server row limit

    n = custom_execute(
        "update myapp.notes set note = :n where id = :i",
        {"n": "Vitals stable", "i": 42})
    if n == 0:
        ...                                     # nothing matched
except DbApiError as e:
    log.error("db api %s %s req=%s", e.status, e.code, e.request_id)
    raise
```

### 8.5 Running it simply (smoke test in 1 minute)

1. Install: `pip install git+<repo-url>` (or `pip install -e .` in this repo).
2. Put the five required settings in `.env` at the project root (or export them):
   ```env
   APP_ID=13
   DB_ACCESS_KEY=<your-access-key>
   DB_CONFIG_PASSWORD=<config-password>
   LOCATION_ID=1
   APP_ENV=live
   ```
3. Run from a terminal, no app needed:
   ```bash
   # saved query by name
   python -c "from aicore import query; print(query('patient_by_mrno', mrno='1234567').dicts())"

   # custom SELECT (only if your key has Custom read)
   python -c "from aicore import custom_query; print(custom_query('select 1 as ok from dual').dicts())"

   # DB reachable through the API? (returns latency in ms)
   python -c "from aicore.dbapi import check_db; print(check_db(), 'ms')"

   # model/key config resolves? (uses the same API)
   python -m aicore GENERATE_MDT
   ```
   Expected: `[{'OK': 1}]` for the custom check (column names come back as the server returns them — usually upper-case on Oracle).
4. Reading the failure:
   | you see | meaning / fix |
   |---|---|
   | `DiscoveryError: cannot decrypt config` | wrong `DB_CONFIG_PASSWORD` — run `python -m aicore --discovery` |
   | `DiscoveryError: no healthy DB Access API endpoint` | every endpoint failed its health check; the message lists each one and why (SSL → set `DB_API_CA_BUNDLE`) |
   | `RequiredEnvMissingError: missing required settings` | one of `APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV` not set (the message lists which), or `.env` not found (set `LIB_AI_ENV_FILE` to the file path) |
   | `DbApiError 0 network_error` | app host can't reach the API host/port |
   | `DbApiError 401/403 … forbidden` | wrong key, or key lacks Custom read/write or INSERT/UPDATE |
   | `DbApiError … invalid_request` | unknown query name, missing/extra bind, or statement type refused |
   | `DbApiError … query_timeout` | too heavy — narrow the filter or request a saved query |
   Always quote the `request id` from the error when asking the admin for help.

---

## 9. Security and data handling

- Never log, return, or store `cfg["api_key"]`. Log `cfg["api_key_meta"]` (already redacted) if you need to identify the key used.
- Don't put PHI beyond what the audit needs into `input`/`output`; prefer references (ids) over raw patient text where the full content already lives elsewhere. History is shared audit data, retained long term.
- `DB_ACCESS_KEY` is a secret: keep in `.env`/secret store, never commit, never log. DB access rules: §8.
- `get_model_config` errors (`ModelLookupError`, `AppNotRegisteredError`, `AmbiguousModelError`) are platform data problems — map them to **503**, not 500.

---

## 10. Complete example (two steps: Gemini → Ollama)

```python
import time
from fastapi import FastAPI, Request
from pydantic import BaseModel
from aicore import add_health_endpoint, ai_history, get_model_config
from pricing import step_cost, PRICING_AS_OF       # your app's pricing table

app = FastAPI()                       # APP_ID=13 in .env
add_health_endpoint(app)              # probes the URLs this app uses

class Req(BaseModel):
    note: str
    mrno: str; requested_by: str; org_id: int; zon_id: int; loc_id: int

@app.post("/summarize")
@ai_history(task_type="SUMMARIZE_NOTE")
async def summarize(req: Req, request: Request):
    in_steps, out_steps = [], []

    def run(n, name, purpose, prompt):
        cfg = get_model_config(purpose=purpose)              # per step, per request
        t0 = time.monotonic()
        text, usage = call_llm(cfg, prompt)                     # your wrapper → (text, usage dict)
        in_steps.append({"step": n, "name": name, "type": "llm",
            "provider": cfg["provider"], "model": cfg["model_name"], "purpose": purpose,
            "params": {"temperature": cfg["temperature"]}, "input": prompt[:2000]})
        out_steps.append({"step": n, "name": name, "type": "llm", "status": "ok",
            "provider": cfg["provider"], "model": cfg["model_name"], "output": text,
            "usage": usage, "cost": step_cost(cfg["provider"], cfg["model_name"], usage),
            "latency_ms": int((time.monotonic() - t0) * 1000), "error": None})
        return text

    entities = run(1, "extract_entities", "EXTRACT_ENTITIES", f"Extract entities:\n{req.note}")
    summary  = run(2, "summarize",        "SUMMARIZE",        f"Summarize using:\n{entities}")

    amounts = [s["cost"]["amount"] for s in out_steps]
    by_prov = {}
    for s in out_steps:
        by_prov[s["provider"]] = by_prov.get(s["provider"], 0.0) + (s["cost"]["amount"] or 0.0)
    return {
        "input":  {"request": {"note_chars": len(req.note), "mrno": req.mrno}, "steps": in_steps},
        "output": {"cost": {"currency": "USD",
                            "total": sum(a for a in amounts if a is not None),
                            "by_provider": by_prov,
                            "total_tokens": sum(s["usage"]["total_tokens"] for s in out_steps),
                            "incomplete": any(a is None for a in amounts),
                            "pricing_as_of": PRICING_AS_OF},
                   "steps": out_steps},
    }                                          # nothing else — the client reads output.steps[-1]["output"]
```

---

## 11. Error reference

| Exception (from `aicore`) | when | HTTP (FastAPI) | action |
|---|---|---|---|
| `RequiredEnvMissingError` (a `DbConfigError`) | any of `APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV` missing, or `APP_ID` not an integer | — (raised at startup by `add_health_endpoint`) | fix `.env` |
| `DbApiError` | any DB Access API failure (`.status .code .message .request_id`) | 500 unless mapped | branch on `.code`; log `.request_id` |
| `ModelLookupError` | no row for (app_id, purpose) | map to 503 | register in AICORE |
| `AppNotRegisteredError` | app_id not registered | map to 503 | contact platform team |
| `AmbiguousModelError` | >1 config rows (data problem) | map to 503 | contact platform team |
| `AIHistoryContextError` | 5 audit fields missing | **automatic 400** | client must send them |
| `AiHistoryFormatError` | handler broke return contract | **automatic 400** | fix the endpoint |

Common mistakes:

| Symptom | Cause | Fix |
|---|---|---|
| `ValueError: task_type is REQUIRED` at import | empty/missing `task_type` | add a meaningful `task_type` |
| 400 `missing: mr_no, loc_id` | client doesn't send audit fields | add them to Form/body/headers |
| 400 `@ai_history contract violated` | return shape wrong (extra top-level key, string/list instead of `request`/`steps`/`cost`, step numbers off, input/output step counts differ) | read the `Problems found:` list in the message and fix to the §6 shape — **no extra keys** |
| route function named `model_config` misbehaves | FastAPI reserved name | rename the function |
| `/health` green but app broken | the model isn't registered (active) for this `APP_ID`, or has no URL, so nothing is probed | register the model/URL in the registry |
| `AppIdMissingError` | `APP_ID` not in `.env` / environment | add `APP_ID=<id>` |

---

## 12. Migrating an EXISTING codebase

1. `pip install` aicore; add the five required settings (`APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV`) to `.env`; run `python -m aicore <id> <purpose>`.
2. **Replace hand-rolled model config / hardcoded keys** (`MODEL=…`, `API_KEY=…`, `URL=…`, `TEMP=…`) with `get_model_config(purpose=...)`; delete the old constants/env keys. Put `APP_ID=<id>` in `.env` — the single source of the app id.
3. **Wrap each AI endpoint:** route → `@ai_history(task_type)` → handler; make the 5 audit fields reach it (Form, JSON, query, or `x-mr-no`/`x-user`/`x-org`/`x-zon`/`x-loc` headers); change the return to the step-wise `{"input", "output"}` (§6) with cost (§7).
4. **Wire `/health`** (§4).
5. **Remove direct DB access** — follow the cleanup list in §8.3 (Instant Client dir, Dockerfile steps, DB credentials, driver imports).
6. Walk the checklist in §13.

Before/after of an endpoint:
```python
# BEFORE
@app.post("/transcribe")
async def transcribe(note: UploadFile, requested_by: str = Form(...)):
    return {"summary": call_llm(note)}

# AFTER
@app.post("/transcribe")
@ai_history(task_type="TRANSCRIBE")
async def transcribe(note: UploadFile, mrno: str = Form(...), requested_by: str = Form(...),
                     org_id: int = Form(...), zon_id: int = Form(...), loc_id: int = Form(...)):
    ...                      # steps + cost as in §10
    return {"input": {...}, "output": {...}}      # only these two keys (§6)
```

---

## 13. Review checklist (for whoever approves the PR)

1. `/health` present (no arguments needed beyond `APP_ID` in `.env`); 503 on dead host.
2. No hardcoded model/key/URL; `get_model_config` per request; purposes registered in AICORE.
3. Every AI endpoint: route → `@ai_history` → handler; non-empty `task_type`.
4. Every `@ai_history` endpoint returns `input.request`, `input.steps[]`, `output.cost`, `output.steps[]`; step numbers match 1:1.
5. Gemini steps have `usage` + numeric `cost.amount`; Ollama steps `amount: 0.0`; `cost.total` equals the sum.
6. Multi-call endpoints: retries/fallbacks appear as their own steps.
7. Payloads fit the 15,000-char cap (references/previews for large content); cost sorts before steps.
8. **No direct DB access:** no `oracledb`/driver imports, no `DB_HOST…DB_PASSWORD`, no Instant Client dir, no Oracle steps in the Dockerfile; data via `query()/execute()` only.
9. No secrets in payloads or logs; pricing table has `pricing_as_of` and every model in use.

---

## 14. Project audit — what the AI must do when this skill is used on a project

Whenever a user asks you to use, apply, adopt or check this skill on their
project (or to "migrate to aicore", "review this app", "make it follow our
standards"), **audit the ENTIRE project first and report — do not just fix the
one thing mentioned.** Partial checks miss the conflicts that matter.

### 14.1 Procedure
1. **Scope:** read the whole project — all source files, routers/blueprints,
   `Dockerfile`/compose, `requirements*.txt`/`pyproject.toml`, `.env*`
   examples, CI/config files. Skip only `.venv`, `node_modules`, `.git`, caches.
   Stay inside the project directory. Read every endpoint's code, including
   early returns and error paths — don't judge from route names.
2. **Don't change anything yet.** Produce the report (§14.3) first; apply fixes
   only after the user agrees (they may want to fix some items themselves).
3. **Read-only on databases:** never run write SQL while auditing.
4. **Be honest about coverage:** list what you could not verify (runtime
   behaviour, remote config, registry contents) instead of marking it PASS.

### 14.2 What to check (each maps to a section of this guide)
| # | Area | Look for → standard |
|---|---|---|
| A | **Setup (§1)** | aicore installed; `.env` has `APP_ID`, `DB_CONFIG_PASSWORD`, `DB_ACCESS_KEY`, `APP_ENV`, `LOCATION_ID`; no `DB_API_URL`; legacy imports (`lib.ai`, `ai_core`) → `from aicore import …`; imports of internals (`_Record`, `_hist_*`, `aicore.db`) |
| B | **Model config (§3)** | hardcoded model names (`gemini-…`, `llama…`), API keys (`AIza…`, `API_KEY=`), provider URLs (`generativelanguage…`, `:11434`), temperature/params constants, `.env` model keys → `get_model_config(purpose)` **per request** (not cached at import) |
| C | **Health (§4)** | **`add_health_endpoint(app)` present exactly once, in EVERY app, even one with no AI endpoint** (missing = FAIL); hand-rolled `/health`/`/healthz`/`/ping`; `@ai_history` on it; removed old args (`providers=`); **prefix rule (§4):** app already has a base path → health under the same one; app has none → must use `prefix="/api/v1/{app_name}"` (bare `/health` on an unprefixed app = FAIL) |
| D | **Every AI endpoint (§5)** | **every route that makes an LLM call MUST have `@ai_history`** — trace each route's call chain (helpers, services, background hand-offs), not just the route body: any path reaching `get_model_config`, a Gemini/Ollama/OpenAI SDK or `httpx` call to an LLM URL means the route is an AI endpoint; a route without the decorator is a FAIL. **Streaming routes (`StreamingResponse`, SSE, generators) cannot use `@ai_history` yet (§5.5):** report each one as a FAIL with the fix "make it non-streaming and return the strict shape" (or an owner-approved exception) — never mark it PASS. Correct form: `@route` → `@ai_history(task_type)` → handler, non-empty `task_type`; the 5 audit fields reach it; `@ai_history` NOT on non-AI endpoints, helpers or `/health`; handler not named `model_config` |
| E | **Return shape (§6, enforced)** | check **every `return`** in each `@ai_history` handler (incl. early/error returns): only `input`+`output`; `input`={`request`,`steps`}; `output`={`cost`,`steps`}; steps are dicts numbered 1..N with `input`/`output`; counts match; **no extra top-level keys** (`summary`, `status`, …); retries/fallbacks as separate steps; payloads within 15,000 chars; failures handled per §6.6 |
| F | **Cost (§7)** | every Gemini step has `usage` + numeric `cost.amount`; Ollama `0.0`; `cost.total` = sum; `pricing_as_of`; pricing table covers every model |
| G | **Database (§8)** | **any direct DB connection = FAIL; remove completely:** driver/ORM imports (`oracledb`, `cx_Oracle`, SQLAlchemy, `psycopg`, `pyodbc`), DSN/engine/pool/session code, `DB_HOST…DB_PASSWORD`/`DB_SERVICE_NAME`/`ORACLE_*` in `.env`, `.env.example`, compose, CI, Helm, settings defaults and README, Instant Client folder, Oracle layers in the Dockerfile, `tnsnames.ora`/wallets, `SELECT 1 FROM DUAL` pings. **Any raw SQL string outside `custom_query`/`custom_execute` = FAIL** (`cursor.execute`, `text(...)`, f-string SQL, executed `.sql` files) → replace with `query("<saved_name>", params)` / `execute(...)` imported from `aicore` (not `aicore.db`); list the SQL needing a new saved query for the admin. Also: `select *`, unbounded scans, `DELETE`/`MERGE`/DDL via `custom_execute`; repeated ad-hoc custom SQL that should be a saved query; missing `DbApiError` handling. After the audit, the project's only DB settings must be `APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV` (+ optional `GITHUB_CONFIGURATION_URL`, `DB_CONFIG_PROXY`) |
| H | **Security (§9)** | secrets/keys/tokens in `input`/`output`/logs; bare `token` key (use `*_tokens`); raw PHI where an id would do |
| I | **Production flags** | `TRACKING_ENABLED=false` in any non-dev config |

### 14.3 Report format
1. **Summary table:** one row per area A–I → `PASS` / `FAIL (n)` / `NOT VERIFIED`.
2. **Findings**, grouped by area, each with: `file:line` · what the code does now ·
   what the standard requires (cite the § number) · the **exact change** to make
   (small before/after snippet for return shapes and model config).
3. **Needs a decision:** items where the right fix depends on the user (e.g. a
   field the client currently reads from an extra top-level key — it must move
   into `output.steps[...]`, and the client must be updated).
4. **Not verified** list, then an offer: "fix all / fix by area / just the report".

When fixing afterwards, re-run the check on what you changed (import the app,
hit the endpoint, confirm a 400 on a bad request and a `PROCESSING → COMPLETED`
row on a good one) and say plainly what was and wasn't tested.
