# DB API endpoint discovery — plan

Problem: every app has the DB Access API URL hard-coded (`DB_API_URL`). If the API host dies,
every app must be redeployed/edited. Goal: move the API to another host (wloas01 / wlspesh2)
by editing ONE file, with no app changes.

## Review of the proposal (what changes)

| Your idea | Recommendation | Why |
|---|---|---|
| "Hash" the URL | **Encrypt**, not hash | A hash is one-way; apps could never read the URL back. Use AES-256-GCM. |
| Encrypt with a key per app | **Also SIGN with Ed25519** | Encryption alone does not stop a forger who has the key (every app has it). The real danger: apps send `X-API-Key` + patient data to whatever URL the config says. If someone takes over the GitHub repo and swaps the URL, they harvest both. A signature means apps only trust configs signed with YOUR private key; apps carry only the public key (not secret). |
| Public GitHub repo | OK **only because** the file is encrypted + signed | Internal host names/IPs must not be readable on a public repo. |
| Poll every 2–5 min | **5 min background poll + immediate refetch on connection failure** (max once / 30 s) | raw.githubusercontent.com caches ~5 min anyway, so polling faster gains nothing. Refetch-on-failure makes failover fast. |
| Fallback wloas01, wlspesh2 | Yes, as the last tier (hard-coded in aicore) | Covers GitHub being unreachable from the server network. |

Also consider (cheap, complementary): an internal DNS alias (e.g. `dbapi.<internal-domain>`) that
you re-point on failure. Put the alias as the primary entry; the JSON file then handles the
cases DNS can't.

## Resolution order (in `aicore`, one place: `dbapi._settings()`)

1. **Remote config** (GitHub raw JSON) — verified signature, decrypted, not expired, `seq` >= cached `seq` (blocks rollback to an old file).
2. **Last-known-good cache** on local disk (survives restarts / GitHub outage).
3. `DB_API_URL` env var (today's behavior, still works for dev/local).
4. **Built-in fallbacks**: wloas01, wlspesh2.

Within the chosen list: probe `GET /health` on the first entry; use first healthy one.
Sticky: keep using it until it fails, then move to next. Re-check primary every poll.

## Write safety (important)

Existing rule stays: `execute`/`custom_execute` are NOT retried after a network error/timeout
(the write may have committed). Failover must not break that:
- Reads: on network error, refetch config, try next endpoint, retry.
- Writes: on network error, do NOT replay on another host; raise as today. Next call uses the new host.
- Only 429/503 (rolled back) may be retried, and may go to the next endpoint.

## Security rules

- Ed25519 **public** key embedded in aicore (not secret). **Private** key lives only with you (offline/password manager), never in the repo or any app.
- AES key (`DB_CONFIG_KEY`) delivered to apps via `.env`/secret store, like `DB_ACCESS_KEY`. `kid` field allows rotation: apps accept 2 keys during a rotation window.
- Host allow-list in aicore: refuse a config whose URL host is outside your internal ranges/suffixes (defence in depth if the signing key ever leaks).
- `expires_at` (e.g. 30 days, re-issued by a scheduled job or by hand) — a stale replayed file is rejected; apps then fall to cache/fallbacks and log loudly.
- Never put `DB_ACCESS_KEY` or any credential in the JSON. It carries URLs only.
- Per-app keys (your request): v1 = one shared AES key (simple). v2 (if you want to revoke one app) = envelope: file holds a data key wrapped per `app_id`. Say if you want v2 now.

## File in the public repo (`endpoints.json`) — see `endpoints.example.json`

Envelope (public, harmless to read): `v, seq, issued_at, expires_at, kid, nonce, ciphertext, sig`.
`sig` = Ed25519 over the canonical bytes of all other fields. Decrypted payload: see
`payload.example.json` (primary + ordered secondaries, health path, poll interval).

## Steps

1. Create GitHub repo `<org>/aicore-endpoints` (public). Branch protection on `main`, 2FA, only you can push (signing already protects, this is belt and braces).
2. Generate Ed25519 keypair + AES-256 key (tool script below). Store private key + AES key safely.
3. Add `tools/publish_endpoints.py`: reads payload JSON → encrypts → signs → writes `endpoints.json` (bumps `seq`, sets expiry). You run it, then `git push`.
4. Add `aicore/endpoints.py`: fetch (ETag/conditional GET, 5 s timeout), verify, decrypt, disk cache, daemon refresh thread, `get_base_url()`, `report_failure()`.
5. Wire into `dbapi._settings()` / retry loop (keep write-safety rules above). New env vars: `DB_CONFIG_URL` (raw GitHub URL), `DB_CONFIG_KEY`. If unset → behaves exactly as today (no breaking change).
6. Tests: tampered file rejected, expired rejected, rollback (`seq`) rejected, GitHub down → cache → fallback, failover on read, no write replay, bad host rejected.
7. Release aicore v3.1.0; roll apps by just adding the two env vars (code unchanged). Keep `DB_API_URL` in `.env` as tier 3 until confident.
8. Failover drill: stop the API on primary, edit payload (swap order), publish, confirm apps move within ~5–10 min (or immediately on next failed call).

## Runbook: "the API host died"

1. Start the API on wlspesh2 (or wloas01).
2. Edit payload: put the new host first. Run `publish_endpoints.py`. `git push`.
3. Apps switch on next failure/refetch (≤ ~10 min). Nothing to touch in the apps.
4. If GitHub itself is down, apps already fall back to wloas01 / wlspesh2 automatically.

## Open questions for you

- Do the app servers have outbound internet to `raw.githubusercontent.com`? (If not, step 1 is useless and we use the fallbacks + DNS alias only, or host the JSON on an internal web server instead.)
- Are all apps Python/aicore, or some other language? Non-Python apps need the same ~60-line resolver ported.
- Is the API on wloas01 and wlspesh2 the same service with the same `DB_ACCESS_KEY`s and the same database? (Failover only works if yes.)
- Ports/URLs for the real hosts (I used placeholders).
