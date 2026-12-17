---
name: aicore
description: >
  Mandatory usage guide for the `aicore` package — read it BEFORE writing or
  changing any code that uses aicore. Covers: resolving LLM model config + live
  API key (get_model_config); the mandatory shared GET /health endpoint;
  @ai_history audit tracking (every AI endpoint returns
  HistoryResult(response, steps) with each LLM call's input, output and cost); database access ONLY through the DB Access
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
2. **`@ai_history` + `HistoryResult`** — one audit row per AI endpoint call (`COMPLETED | ERROR`, written with one INSERT when the call ends) in the audit-history table: the request that hit the route, the response, and every LLM call's input, output and cost.
3. **`add_health_endpoint`** — the **mandatory** shared `GET /health`.
4. **DB Access API client** — `query / execute / custom_query / custom_execute`. **The only way an app touches a database.**

**MUST / MUST NOT** below are mandatory (reviewers reject the app without
them); **SHOULD** is a strong default. Read this whole file before writing
code that uses aicore.

> **Status of enforcement.** The library *enforces* (HTTP 400 + `ERROR` row):
> `task_type` present, and that **every return of an `@ai_history` handler is
> a `HistoryResult`** whose `steps` are dicts with exactly `input` and
> `output` (§6). It does **not** check what is *inside* a step's input/output
> (prompt, model, `usage`, `cost`, …) — that content is the app's
> responsibility and is still **mandatory by this standard** (§6.2, §7).
> The 5 audit fields are looked up in the request and stored when found,
> NULL when not; they never cause a rejection (§5.3).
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
from aicore import (get_model_config, ai_history, HistoryResult, add_health_endpoint,
                    query, execute, custom_query, custom_execute, DbApiError)
```
Don't import internals (`_Record`, `_hist_*`, `aicore.db`).

---

## 2. Mandatory checklist (copy into every PR)

- [ ] **Model config via `get_model_config(purpose)`** — no hardcoded model names, keys, URLs, temperatures. Called per request, never cached at import.
- [ ] **`GET /health` wired** with `add_health_endpoint(app)` — it probes exactly the URLs `APP_ID` uses, from the DB (§4). App has no base path → `prefix="/api/v1/{app_name}"`.
- [ ] **Every AI endpoint** is `@route` → `@ai_history(task_type)` → function (§5).
- [ ] **Audit fields** `mrno, requested_by, org_id, zon_id, loc_id`: the client sends them where it has them (form, JSON body, query or `x-…` headers); missing ones are stored as NULL (§5.3).
- [ ] **AI endpoints only (`@ai_history`):** **every** return path is `HistoryResult(response=<client response>, steps=[{"input": …, "output": …}, …])` — one step per LLM call / stage (§6, enforced). `response` keeps the app's existing shape. Non-AI endpoints: no required shape.
- [ ] **Each step carries the standard content** (§6.2): input = what was sent (provider, model, params, prompt); output = what came back + `usage` + `cost`.
- [ ] **Cost recorded in the step output** for every Gemini (paid) call; Ollama recorded as `0` (§7).
- [ ] **No direct database connection** — no `oracledb`, no Instant Client, no DB credentials; all data access through `query()/execute()` (§8).
- [ ] **No Oracle Instant Client folder and no Oracle layers in the Dockerfile** (§8.3).
- [ ] **No secrets** in input/output/logs (§9).
- [ ] `TRACKING_ENABLED` is **not** `false` in production.
- [ ] Tested: good request → one `COMPLETED` row with the request, response and steps; wrong return → 400 + `ERROR` row; LLM host down → `/health` 503.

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
3. **MUST** use the library's endpoint. Don't hand-roll `/health`, don't wrap it in `@ai_history`.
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
One audit row in the audit-history table **per endpoint call** (not per LLM
call), written with **one INSERT when the call has finished**:

| status | when | `INPUT_JSON` | `OUTPUT_JSON` |
|---|---|---|---|
| `COMPLETED` | handler returned a valid `HistoryResult` | `{"request": …, "steps": [step inputs]}` | `{"response": …, "steps": [step outputs]}` |
| `ERROR` | handler raised, or broke the return contract | `{"request": …}` | `{"error": "…", "exception": "…"}` |

There is no row while a call is running; if the process dies mid-call, no row
is written.

### 5.2 Where to use it
| Use on | Don't use on |
|---|---|
| Every HTTP endpoint that calls an LLM (Gemini / Ollama / any provider) or produces an AI result | `/health` |
| Sync or async handlers | Helpers, utilities, background functions — decorate the route that calls them |
| Endpoints that chain several LLM calls (still **one** decorator, steps inside) | Each inner LLM call (never decorate per step) |

### 5.3 Placement and arguments
```python
@app.post("/summarize")                                        # 1. route (outermost)
@ai_history(task_type="SUMMARIZE_NOTE")                       # 2. aicore
async def summarize(req: Req):                                 # 3. handler
    ...
    return HistoryResult(response=..., steps=[...])            # §6
```
- `app_id` — optional: defaults to `APP_ID` in `.env` (missing → `AppIdMissingError` at import). Pass it explicitly only to override.
- `task_type` — **non-empty, stable, UPPER_SNAKE, unique per endpoint purpose**. Empty → `ValueError` at import. Never build it dynamically from user input.
- **The request is captured for you** (§6): no `request: Request` parameter is needed (declaring one is fine).
- **Audit columns** `MRNO, REQUESTED_BY, ORG_ID, ZON_ID, LOC_ID` are looked up in the request, in this order: an explicit mapping on the decorator → the handler's arguments (e.g. `Form(...)` fields, a body model) → the JSON body / form fields → query params → headers `x-mr-no / x-user / x-org / x-zon / x-loc`. Synonyms are accepted (`mrno`, `mr_number`, `username`, `location_id`, …). **Found → stored; not found or blank → NULL.** The call is never rejected for them.
- A field nested deeper in the body is not found automatically — map it: `@ai_history(task_type="T", mr_no="req.patient.mrno")` (dotted path into the handler's arguments).

### 5.4 Don'ts
- **Never** catch `AiHistoryFormatError` to "make it work". A contract breach is a bug in the endpoint.
- **Never** `TRACKING_ENABLED=false` in production.
- Don't touch library internals (`_Record`, `_hist_*`).
- Tracking-DB failures are swallowed by the library; they will not break your endpoint — but also won't tell you. Watch logger `aicore.history` (`ai_history: insert failed …`).

### 5.5 Streaming responses are NOT supported (yet)

`@ai_history` **cannot be used on a streaming endpoint for now** — streaming support will be added to `aicore` later. This covers `StreamingResponse`, SSE / `EventSourceResponse`, and handlers that are (async) generators (`yield`). The library refuses them loudly:
- handler is a generator function → `ValueError` at import time;
- handler returns a stream (directly or as `HistoryResult.response`) → automatic **HTTP 400** with the message "`@ai_history` does NOT support streaming responses (yet)" + an `ERROR` row.

**What to tell the user / what to do:** an LLM endpoint must stay audited, so the default fix is to **make it non-streaming** — collect the full model output, then return `HistoryResult` (§6). Removing `@ai_history` from a streaming LLM route is a deviation (its calls are then NOT audited): only with the platform owner's explicit approval, and the audit report must list it as an accepted exception. Don't work around it (e.g. wrapping the stream in a fake response, or `TRACKING_ENABLED=false`).

### 5.6 Database side (admin, once per server)
History is written through the DB Access API saved query **`ai_history_insert`**;
every app's `DB_ACCESS_KEY` must be allowed to call it. The library sends these
13 binds: `app_id, priority, task_id, task_type, mr_no, input_json, output_json,
requested_by, elapsed_seconds, org_id, zon_id, loc_id, status`.

```sql
INSERT INTO AICORE.AI_REQUEST_PROCESSING_HIST (
    APP_ID, PRIORITY, TASK_ID, TASK_TYPE, MRNO,
    INPUT_JSON, OUTPUT_JSON, REQUESTED_BY,
    REQUESTED_DATE, AI_REQUESTED_DATE, AI_RESPONSE_DATE,
    ORG_ID, ZON_ID, LOC_ID, STATUS
) VALUES (
    :app_id, :priority, :task_id, :task_type, :mr_no,
    :input_json, :output_json, :requested_by,
    SYSDATE - :elapsed_seconds/86400, SYSDATE - :elapsed_seconds/86400, SYSDATE,
    :org_id, :zon_id, :loc_id, :status
)
```
Both dates come from the DB clock: the request time is the response time minus
the call's duration. A key without this permission → every call logs
`ai_history: insert failed … 403 forbidden … not allowed to call 'ai_history_insert'`
and no row is written.

---

## 6. Return structure — `HistoryResult` (the standard)

> **Scope: AI endpoints only.** This structure (and the cost rules in §7)
> applies **only to endpoints decorated with `@ai_history`** — i.e. endpoints
> that make LLM calls. For every other endpoint (CRUD, lookups, uploads,
> `/health`, internal utilities) there is **no required shape**; return
> whatever the client needs, and don't decorate them with `@ai_history` just
> to get a history row.

**Every** return of an `@ai_history` handler — including early returns and
handled-error returns — is a `HistoryResult`:

```python
from aicore import HistoryResult

return HistoryResult(
    response={"summary": summary, "status": "ok"},   # what the client receives — the app's own shape, unchanged
    steps=[
        {"input": {...}, "output": {...}},           # step 1: one LLM call (or other stage)
        {"input": {...}, "output": {...}},           # step 2 ...
    ],
)
```

- **`response`** — exactly what the client gets back, in whatever shape the app
  already uses (dict, list, pydantic model, or a `JSONResponse` with its own
  status code). Existing frontends keep working; nothing is added to it.
- **`steps`** — one `{"input": …, "output": …}` per LLM call or other stage, in
  the order they ran. What goes *inside* `input`/`output` is any JSON the app
  builds — but it must follow the standard content in §6.2.

**What the library stores (one row, two CLOBs):**
```jsonc
INPUT_JSON  = {"request":  { /* what hit the route — captured automatically, see below */ },
               "steps":    [ /* steps[0].input, steps[1].input, ... */ ]}
OUTPUT_JSON = {"response": { /* HistoryResult.response */ },
               "steps":    [ /* steps[0].output, steps[1].output, ... */ ]}
```
Step *i*'s input is `INPUT_JSON.steps[i]` and its output is `OUTPUT_JSON.steps[i]`.

**The request is captured automatically** — don't copy it into a step:
`{"method", "path", "query", "body"}`. A JSON body is stored as sent; a form
(urlencoded or multipart) is converted to JSON; an uploaded file becomes
`{"type": "file", "filename", "size", "content": "<binary omitted>"}` — file
bytes are never stored. Headers are not stored.

**Enforced by the library (HTTP 400 listing every problem, row written `ERROR`):**
- the return value is a `HistoryResult` — a plain dict (including the old
  `{"input", "output"}` shape), list or string is rejected;
- `steps` is a list; each step is a dict with **exactly** `input` and `output`
  (a missing one, or any extra key next to them, is rejected — put extra data
  *inside* `input`/`output`);
- `response` is not a stream (§5.5).

### 6.1 Definitions
- A **step** is one unit of work in the request: an LLM call, or a non-LLM stage (OCR, DB lookup, rule check, parsing).
- Steps are listed in execution order; the list position is the step number.
- A single-call endpoint still has exactly **one** step. Never skip it because "it's only one call".
- Retries and fallbacks (e.g. Gemini fails → Ollama) are **separate steps** (so a retried paid call is visible and costed).
- Parallel calls: one step each, in submission order.

### 6.2 Standard step content (MUST — not checked by the library)

Reviewers and the audit (§14) check this; history is unreadable without it.

```jsonc
{
  "input": {
    "name": "extract_entities",            // stable snake_case
    "type": "llm",                          // "llm" | "tool"
    "provider": "GEMINI",                   // from cfg["provider"]; omit for tool
    "model": "gemini-2.5-flash",            // from cfg["model_name"]; omit for tool
    "purpose": "EXTRACT_ENTITIES",          // purpose passed to get_model_config
    "params": {"temperature": 0.2},         // inference params actually used
    "prompt": "<exactly what was sent to the model>"
  },
  "output": {
    "status": "ok",                         // "ok" | "error" | "skipped"
    "text": "<what the step produced>",     // or "result": {...} for structured output
    "usage": {"input_tokens": 1200, "output_tokens": 180, "thinking_tokens": 40, "total_tokens": 1420},
    "cost": {"currency": "USD", "amount": 0.000412, "billable": true},
    "latency_ms": 840,
    "error": null                           // {"type", "message"} on error; never stack traces or keys
  }
}
```

| key | rule |
|---|---|
| `input.name`, `input.type`, `output.status` | always |
| `input.provider`, `input.model`, `input.params` | always for `llm` |
| `input.prompt` (or the payload sent) | always — enough to replay the step |
| `output.text` / `output.result` | the step's result (`null` on error) |
| `output.usage` | always for `llm` (tokens as reported by the provider) |
| `output.cost` | **always** (§7): real amount for paid calls; `{"amount": 0.0, "billable": false}` for free/local calls and `tool` steps |
| `output.latency_ms` | always |
| `output.error` | `null` on ok; `{"type","message"}` on error |

There is no request-level cost block: the request's cost is the sum of
`OUTPUT_JSON.steps[*].cost.amount`.

### 6.3 Chained steps
Step N's `input` stores exactly what was sent to the model in step N (including
anything derived from step N-1). Don't store only the "original" input and
infer the rest — an auditor must be able to replay each step from its input.

### 6.4 Size limits (this bites!)
- Each of `INPUT_JSON` / `OUTPUT_JSON` is capped at **15,000 characters** and
  **truncated mid-string** (the JSON is then no longer parseable). Keys are
  serialized **sorted alphabetically**, so `request` comes before `steps` in the
  input and `response` before `steps` in the output — **a large request body or
  response pushes the steps (and their cost) out first.**
- Therefore: keep `response` compact, and keep step `input`/`output` compact. For
  large documents/images/audio, store a reference (id, filename, size, sha256)
  or a short preview (first ~500 chars) in the step instead of the full body.
  If clients post very large JSON bodies to an AI endpoint, prefer a file upload
  (stored as filename/size only) or an id the endpoint resolves. **Never lose
  the cost data to truncation.**
- Fields with names such as `token`, `api_key`, `secret`, `password`, `authorization` are masked to `"***"` — keep token *counts* in `*_tokens` keys (e.g. `input_tokens`), not a bare `token` key.

### 6.5 Failures
- **A step fails but the request continues** (fallback, partial result): record that step with `output.status: "error"` + `output.error`, keep going, return `HistoryResult` normally. Failed paid calls that were still billed keep their `usage`/`cost`.
- **The request fails entirely — preferred:** catch at the endpoint boundary and still return `HistoryResult`, with the client error as the response and the steps already made:
  ```python
  from fastapi.responses import JSONResponse
  return HistoryResult(
      response=JSONResponse(status_code=502, content={"detail": "LLM unavailable"}),
      steps=steps,                      # the calls already made, with their cost
  )
  ```
  The client gets the 502; the row is `COMPLETED` and keeps every step and its cost, with `{"status_code": 502, "body": …}` in `OUTPUT_JSON.response`.
- **Raising** (e.g. `HTTPException`) also works, but the row is `ERROR` with only `{"error", "exception"}` — **the steps and cost of calls already made are lost from history.** Use it only when no paid call was made yet.

---

## 7. Cost — every paid call

### 7.1 Rules
1. **Every Gemini call MUST carry `usage` + `cost` in its step `output`** (§6.2). This includes retries, fallbacks, and failed-but-billed calls.
2. **Ollama is free**: `cost = {"currency": "USD", "amount": 0.0, "billable": false}`. Still record `usage` (token counts) and `latency_ms`.
3. Any other paid provider added later follows the Gemini rule; only self-hosted/local models are `billable: false`.
4. Cost is computed **from the provider's reported usage**, never estimated from prompt length when real counts exist.
5. Currency is `USD`. Use full precision (don't round to cents — a request costs fractions of a cent). The library computes no totals: the request's cost is the sum of the steps' `cost.amount`.
6. Pricing lives in **one place per app** (a `pricing.py` constant table with `pricing_as_of`), **not** inline in endpoints. When Google changes prices, update that one table. **Verify the numbers against Google's current price list; the ones below are illustrative.**

### 7.2 Where the token counts come from
| Provider | Response field → `usage` |
|---|---|
| Gemini | `usageMetadata.promptTokenCount` → `input_tokens`; `candidatesTokenCount` → `output_tokens`; `thoughtsTokenCount` → `thinking_tokens`; `totalTokenCount` → `total_tokens` |
| Ollama | `prompt_eval_count` → `input_tokens`; `eval_count` → `output_tokens`; thinking = 0 |

Gemini bills **thinking tokens at the output rate** — include them in cost. Audio/image input may price differently from text; price per modality if the model's table distinguishes it.

### 7.3 Reference helper (put in your app's `pricing.py`)

```python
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
                "note": f"no price configured for {model}", "pricing_as_of": PRICING_AS_OF}
    out_tokens = usage["output_tokens"] + usage.get("thinking_tokens", 0)
    amount = (usage["input_tokens"] * price["input"] + out_tokens * price["output"]) / 1_000_000
    return {"currency": "USD", "amount": amount, "billable": True, "pricing_as_of": PRICING_AS_OF}
```

An unknown paid model must produce `amount: null` + a note — **never `0`**, which would look like "free".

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
- Don't put PHI beyond what the audit needs into step `input`/`output` or the `response`; prefer references (ids) over raw patient text where the full content already lives elsewhere. Remember the request body is stored automatically (§6). History is shared audit data, retained long term.
- `DB_ACCESS_KEY` is a secret: keep in `.env`/secret store, never commit, never log. DB access rules: §8.
- `get_model_config` errors (`ModelLookupError`, `AppNotRegisteredError`, `AmbiguousModelError`) are platform data problems — map them to **503**, not 500.

---

## 10. Complete example (two steps: Gemini → Ollama)

```python
import time
from typing import Optional
from fastapi import FastAPI
from pydantic import BaseModel
from aicore import HistoryResult, add_health_endpoint, ai_history, get_model_config
from pricing import step_cost                      # your app's pricing table (§7.3)

app = FastAPI()                       # APP_ID=13 in .env
add_health_endpoint(app)              # probes the URLs this app uses

class Req(BaseModel):
    note: str
    mrno: Optional[str] = None        # audit fields: stored when sent, NULL when not
    requested_by: Optional[str] = None
    org_id: Optional[int] = None; zon_id: Optional[int] = None; loc_id: Optional[int] = None

def llm_step(name: str, purpose: str, prompt: str) -> dict:
    """One LLM call → one history step {"input", "output"} (§6.2)."""
    cfg = get_model_config(purpose=purpose)              # per step, per request
    t0 = time.monotonic()
    text, usage = call_llm(cfg, prompt)                  # your wrapper → (text, usage dict)
    return {
        "input":  {"name": name, "type": "llm", "provider": cfg["provider"],
                   "model": cfg["model_name"], "purpose": purpose,
                   "params": {"temperature": cfg["temperature"]}, "prompt": prompt[:2000]},
        "output": {"status": "ok", "text": text, "usage": usage,
                   "cost": step_cost(cfg["provider"], cfg["model_name"], usage),
                   "latency_ms": int((time.monotonic() - t0) * 1000), "error": None},
    }

@app.post("/summarize")
@ai_history(task_type="SUMMARIZE_NOTE")
async def summarize(req: Req):
    s1 = llm_step("extract_entities", "EXTRACT_ENTITIES", f"Extract entities:\n{req.note}")
    s2 = llm_step("summarize", "SUMMARIZE", f"Summarize using:\n{s1['output']['text']}")
    return HistoryResult(
        response={"summary": s2["output"]["text"]},     # what the client gets — your own shape
        steps=[s1, s2],
    )
```

The request body (note + audit fields) is captured by the decorator; the row
gets `INPUT_JSON = {"request": …, "steps": [s1.input, s2.input]}` and
`OUTPUT_JSON = {"response": {"summary": …}, "steps": [s1.output, s2.output]}`.

---

## 11. Error reference

| Exception (from `aicore`) | when | HTTP (FastAPI) | action |
|---|---|---|---|
| `RequiredEnvMissingError` (a `DbConfigError`) | any of `APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV` missing, or `APP_ID` not an integer | — (raised at startup by `add_health_endpoint`) | fix `.env` |
| `DbApiError` | any DB Access API failure (`.status .code .message .request_id`) | 500 unless mapped | branch on `.code`; log `.request_id` |
| `ModelLookupError` | no row for (app_id, purpose) | map to 503 | register in AICORE |
| `AppNotRegisteredError` | app_id not registered | map to 503 | contact platform team |
| `AmbiguousModelError` | >1 config rows (data problem) | map to 503 | contact platform team |
| `AiHistoryFormatError` | handler did not return a valid `HistoryResult` (or returned a stream) | **automatic 400** + `ERROR` row | fix the endpoint |

Common mistakes:

| Symptom | Cause | Fix |
|---|---|---|
| `ValueError: task_type is REQUIRED` at import | empty/missing `task_type` | add a meaningful `task_type` |
| `MRNO` / `ORG_ID` … NULL in history | the client didn't send that field, or it is nested deeper in the body | send it (form, JSON, query or `x-…` header), or map it on the decorator (§5.3) |
| 400 `@ai_history contract violated` | the handler returned a dict/list/string instead of `HistoryResult`, or a step is not `{"input", "output"}` (missing key, extra key, not a dict) | read the `Problems found:` list in the message and fix to the §6 shape |
| log `ai_history: insert failed … 403 forbidden … 'ai_history_insert'` | the app's key may not call the history saved query | ask the admin to grant `ai_history_insert` to the key (§5.6) |
| log `no enabled DB Access API endpoint has environment 'dev'` | no endpoint in the published config is tagged with your `APP_ENV` | tag the endpoints in `db_access_conf.json`, re-encrypt and publish; check with `python -m aicore --discovery` |
| route returns 200 but no history row | a history write failure is only logged | read logger `aicore.history` for the `insert failed` line |
| route function named `model_config` misbehaves | FastAPI reserved name | rename the function |
| `/health` green but app broken | the model isn't registered (active) for this `APP_ID`, or has no URL, so nothing is probed | register the model/URL in the registry |
| `AppIdMissingError` | `APP_ID` not in `.env` / environment | add `APP_ID=<id>` |

---

## 12. Migrating an EXISTING codebase

1. `pip install` aicore; add the five required settings (`APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV`) to `.env`; run `python -m aicore <id> <purpose>`.
2. **Replace hand-rolled model config / hardcoded keys** (`MODEL=…`, `API_KEY=…`, `URL=…`, `TEMP=…`) with `get_model_config(purpose=...)`; delete the old constants/env keys. Put `APP_ID=<id>` in `.env` — the single source of the app id.
3. **Wrap each AI endpoint:** route → `@ai_history(task_type)` → handler; wrap **every** return in `HistoryResult(response=<the existing response, unchanged>, steps=[…])` with one `{"input", "output"}` step per LLM call (§6) carrying its cost (§7). The frontend needs no change. Have clients send the audit fields where they have them (form, JSON, query or `x-…` headers).
4. **Wire `/health`** (§4).
5. **Remove direct DB access** — follow the cleanup list in §8.3 (Instant Client dir, Dockerfile steps, DB credentials, driver imports).
6. Walk the checklist in §13.

Before/after of an endpoint:
```python
# BEFORE
@app.post("/transcribe")
async def transcribe(note: UploadFile, requested_by: str = Form(...)):
    return {"summary": call_llm(note)}

# AFTER — same response for the client, plus history
@app.post("/transcribe")
@ai_history(task_type="TRANSCRIBE")
async def transcribe(note: UploadFile, requested_by: str = Form(...),
                     mrno: Optional[str] = Form(None)):              # audit fields: optional
    step = llm_step("transcribe", "TRANSCRIBE", await read_text(note))   # as in §10
    return HistoryResult(response={"summary": step["output"]["text"]}, steps=[step])
```

---

## 13. Review checklist (for whoever approves the PR)

1. `/health` present (no arguments needed beyond `APP_ID` in `.env`); 503 on dead host.
2. No hardcoded model/key/URL; `get_model_config` per request; purposes registered in AICORE.
3. Every AI endpoint: route → `@ai_history` → handler; non-empty `task_type`.
4. Every return path of every `@ai_history` endpoint is `HistoryResult(response=…, steps=[{"input", "output"}, …])`; `response` is the client's existing shape.
5. Step content follows §6.2: Gemini steps have `usage` + numeric `cost.amount` in `output`; Ollama / tool steps `amount: 0.0`.
6. Multi-call endpoints: retries/fallbacks appear as their own steps; full-request failures after a paid call return `HistoryResult` with an error response (§6.5), not a bare raise.
7. Payloads fit the 15,000-char cap (references/previews for large content; compact `response`).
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
| D | **Every AI endpoint (§5)** | **every route that makes an LLM call MUST have `@ai_history`** — trace each route's call chain (helpers, services, background hand-offs), not just the route body: any path reaching `get_model_config`, a Gemini/Ollama/OpenAI SDK or `httpx` call to an LLM URL means the route is an AI endpoint; a route without the decorator is a FAIL. **Streaming routes (`StreamingResponse`, SSE, generators) cannot use `@ai_history` yet (§5.5):** report each one as a FAIL with the fix "make it non-streaming and return `HistoryResult`" (or an owner-approved exception) — never mark it PASS. Correct form: `@route` → `@ai_history(task_type)` → handler, non-empty `task_type`; audit fields sent by clients where available (NULL otherwise — not a FAIL); `@ai_history` NOT on non-AI endpoints, helpers or `/health`; handler not named `model_config` |
| E | **Return shape (§6, enforced)** | check **every `return`** in each `@ai_history` handler (incl. early/error returns): a `HistoryResult` — a plain dict, the old `{"input", "output"}` shape, or a bare value is a FAIL; `response` = the client's shape; each step is exactly `{"input", "output"}`; one step per LLM call, retries/fallbacks as separate steps; step content per §6.2 (name, type, provider, model, params, prompt / status, result, usage, cost, latency_ms, error); payloads within 15,000 chars; failures handled per §6.5 |
| F | **Cost (§7)** | every Gemini step's `output` has `usage` + numeric `cost.amount`; Ollama / tool steps `0.0`; unknown model → `amount: null` + note, never `0`; `pricing_as_of`; pricing table covers every model |
| G | **Database (§8)** | **any direct DB connection = FAIL; remove completely:** driver/ORM imports (`oracledb`, `cx_Oracle`, SQLAlchemy, `psycopg`, `pyodbc`), DSN/engine/pool/session code, `DB_HOST…DB_PASSWORD`/`DB_SERVICE_NAME`/`ORACLE_*` in `.env`, `.env.example`, compose, CI, Helm, settings defaults and README, Instant Client folder, Oracle layers in the Dockerfile, `tnsnames.ora`/wallets, `SELECT 1 FROM DUAL` pings. **Any raw SQL string outside `custom_query`/`custom_execute` = FAIL** (`cursor.execute`, `text(...)`, f-string SQL, executed `.sql` files) → replace with `query("<saved_name>", params)` / `execute(...)` imported from `aicore` (not `aicore.db`); list the SQL needing a new saved query for the admin. Also: `select *`, unbounded scans, `DELETE`/`MERGE`/DDL via `custom_execute`; repeated ad-hoc custom SQL that should be a saved query; missing `DbApiError` handling. After the audit, the project's only DB settings must be `APP_ID`, `DB_ACCESS_KEY`, `DB_CONFIG_PASSWORD`, `LOCATION_ID`, `APP_ENV` (+ optional `GITHUB_CONFIGURATION_URL`, `DB_CONFIG_PROXY`) |
| H | **Security (§9)** | secrets/keys/tokens in `input`/`output`/logs; bare `token` key (use `*_tokens`); raw PHI where an id would do |
| I | **Production flags** | `TRACKING_ENABLED=false` in any non-dev config |

### 14.3 Report format
1. **Summary table:** one row per area A–I → `PASS` / `FAIL (n)` / `NOT VERIFIED`.
2. **Findings**, grouped by area, each with: `file:line` · what the code does now ·
   what the standard requires (cite the § number) · the **exact change** to make
   (small before/after snippet for return shapes and model config).
3. **Needs a decision:** items where the right fix depends on the user (e.g.
   which audit fields a client can send, or whether a large request body should
   become a file upload / id to stay within the size cap).
4. **Not verified** list, then an offer: "fix all / fix by area / just the report".

When fixing afterwards, re-run the check on what you changed (import the app,
hit the endpoint, confirm the client still gets its old response, and one
`COMPLETED` row with the request, response and steps) and say plainly what was
and wasn't tested.
