"""DB Access API endpoint discovery from an encrypted, centrally published config.

Instead of hard-coding the API URL in every app, aicore downloads one
encrypted JSON file (AES-256-GCM, key derived with Argon2id from a password),
decrypts it, and picks the DB Access API endpoint to use:

Only endpoints of **this app's environment** are used (``APP_ENV``, e.g.
``dev``, ``qa``, ``live``; matched against each endpoint's ``"environment"``,
case ignored). A live app never falls over to a dev or qa server. Endpoints
with no ``"environment"`` are never used.

Within that environment:

1. endpoints of **this app's location** (``LOCATION_ID``, e.g. ``001`` or ``1``),
   enabled ones only, lowest ``priority`` first;
2. then every **other location**, in key order, same rule
   (also used when ``LOCATION_ID`` is unset or not in the file).

The first endpoint whose health check (``GET <url><health_path>``) answers
2xx is used, and kept until a call to it fails with a network error, the
re-check interval passes, or the config's endpoints change.

Updates: the config is downloaded once on first use and saved locally (if
that download fails, the last good local copy is used). GitHub is asked
again when the DB Access API cannot be reached: a call fails with a
network error (checked in the background) or no endpoint is healthy (checked
right away, then the new endpoints are tried). At most once per 30 s. The
check is a conditional GET (ETag), so an unchanged file costs one tiny
request. A changed file replaces the current config only after it has
downloaded AND decrypted successfully; on any failure the current config
stays in use. Also, as a safety net for changes that break nothing (e.g. a
new top-priority server), every 1 hour + random 1-15 minutes.

Configuration (environment / .env):
  REQUIRED (missing → RequiredEnvMissingError, see aicore.env.require_env):
    APP_ID               this app's registry id
    DB_ACCESS_KEY        this app's DB Access API key
    DB_CONFIG_PASSWORD   password to decrypt the config
    LOCATION_ID          this app's location (e.g. 1 == 001, 114)
    APP_ENV              this app's environment: dev, qa, live
  OPTIONAL:
    GITHUB_CONFIGURATION_URL  where the encrypted config lives (https URL or local path)
                         default: https://raw.githubusercontent.com/pydashninja/configuration/main/db_access_conf.json
    DB_CONFIG_PROXY      proxy for downloading the config only, e.g. http://proxy:8002.
                         Not set → the machine's proxy is used (HTTP(S)_PROXY, or on
                         Windows the system proxy settings); none → direct.
    DB_CONFIG_GITHUB_TOKEN  read-only GitHub token (optional): checks via the GitHub
                         API, which sees a change within ~1 min. Without it the raw
                         URL is used, which GitHub's CDN may serve stale for 5 min.
    DB_CONFIG_FAILURE_CHECK_SECONDS  min gap between failure-triggered checks (default 30)
    DB_CONFIG_POLL_SECONDS  timed safety check every N seconds  (default 3600; 0 = off)
    DB_CONFIG_POLL_JITTER   + random 60..N seconds, so apps spread out    (default 900)
    DB_CONFIG_STARTUP_ATTEMPTS       downloads tried at start-up with no local copy (default 3)
    DB_CONFIG_STARTUP_RETRY_SECONDS  wait between them, and between background retries (default 60)
    DB_CONFIG_CACHE      local copy of the last good (still encrypted) config
                         default: ~/.aicore/db_access_conf.enc.json
    DB_API_RECHECK_SECONDS  re-check endpoint health this often           (default 300)
    DB_API_CA_BUNDLE     CA certificate file to verify the API's HTTPS certificate
    DB_API_VERIFY_SSL    0 = do not verify HTTPS certificates (not recommended)

Start-up: the first use downloads the config. If that fails and a last good
local copy exists, that copy is used straight away (and kept until a new
config downloads fine). With NO local copy, the download is retried
(``DB_CONFIG_STARTUP_ATTEMPTS`` times in all, default 3, ``DB_CONFIG_STARTUP_RETRY_SECONDS``
apart, default 60). If every attempt fails, the app does not work: every DB
call raises ``DiscoveryError`` while a background thread keeps retrying every
``DB_CONFIG_STARTUP_RETRY_SECONDS``; once a download succeeds, calls work.
Call ``load_config()`` at app start-up to do this before serving requests.

``DB_CONFIG_PASSWORD`` is required. ``DB_API_URL`` is never used.

Diagnose from a shell:  ``python -m aicore --discovery``
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, List, Optional, Union

from .db import DbConfigError

__all__ = [
    "enabled", "resolve_base_url", "report_failure", "load_config",
    "candidate_endpoints", "ssl_verify", "decrypt_config", "DiscoveryError",
    "check_for_update",
    "DEFAULT_CONFIG_URL",
]

log = logging.getLogger("aicore.discovery")

DEFAULT_CONFIG_URL = ("https://raw.githubusercontent.com/pydashninja/"
                      "configuration/main/db_access_conf.json")
_DEFAULT_HEALTH_PATH = "/api/v1/db/health"
_FORMAT_VERSION = 1


class DiscoveryError(DbConfigError):
    """The encrypted config could not be loaded, or no endpoint is healthy."""


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #

def _require() -> None:
    from .env import require_env   # late import: avoids an import cycle
    require_env()


def _password() -> Optional[str]:
    return os.getenv("DB_CONFIG_PASSWORD") or None


def enabled() -> bool:
    """Discovery is on when a config password is available."""
    return _password() is not None


def _config_url() -> str:
    return (os.getenv("GITHUB_CONFIGURATION_URL") or "").strip() or DEFAULT_CONFIG_URL


def _cache_path() -> str:
    return (os.getenv("DB_CONFIG_CACHE")
            or os.path.join(os.path.expanduser("~"), ".aicore",
                            "db_access_conf.enc.json"))


def _recheck_seconds() -> float:
    """How long a healthy endpoint is trusted before the list is re-checked."""
    return float(os.getenv("DB_API_RECHECK_SECONDS") or 300)


def ssl_verify() -> Union[bool, str]:
    """``verify`` value for requests: CA bundle path, True, or False."""
    if os.getenv("DB_API_VERIFY_SSL", "1").strip().lower() in ("0", "false", "no"):
        return False
    return os.getenv("DB_API_CA_BUNDLE") or True


# --------------------------------------------------------------------------- #
# decryption (same file format as config_crypt.py)
# --------------------------------------------------------------------------- #

def decrypt_config(blob: dict, password: str) -> dict:
    """Decrypt an encrypted config envelope → the plain config dict."""
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    except ImportError as exc:  # pragma: no cover
        raise DiscoveryError("the 'cryptography' package (>= 44) is required "
                             "for DB_CONFIG_PASSWORD discovery") from exc

    if (not isinstance(blob, dict) or blob.get("v") != _FORMAT_VERSION
            or blob.get("alg") != "AES-256-GCM" or blob.get("kdf") != "Argon2id"):
        raise DiscoveryError("config is not a supported encrypted file "
                             "(expected v=1, AES-256-GCM, Argon2id)")
    try:
        header = {k: blob[k] for k in ("v", "alg", "kdf", "kdf_params", "salt")}
        p = blob["kdf_params"]
        key = Argon2id(salt=base64.b64decode(blob["salt"]), length=32,
                       iterations=int(p["iterations"]), lanes=int(p["lanes"]),
                       memory_cost=int(p["memory_cost"])
                       ).derive(password.encode("utf-8"))
        aad = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
        plain = AESGCM(key).decrypt(base64.b64decode(blob["nonce"]),
                                    base64.b64decode(blob["data"]), aad)
    except InvalidTag:
        raise DiscoveryError("cannot decrypt config: wrong DB_CONFIG_PASSWORD "
                             "or the file was modified") from None
    except (KeyError, TypeError, ValueError) as exc:
        raise DiscoveryError(f"malformed encrypted config: {exc}") from None
    return json.loads(plain)


# --------------------------------------------------------------------------- #
# downloading (conditional GET with ETag) + local cache
# --------------------------------------------------------------------------- #

def _github_api_url(raw_url: str) -> Optional[str]:
    """raw.githubusercontent.com/<owner>/<repo>/<ref>/<path> → contents API URL."""
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/(.+)$",
                 raw_url.split("?", 1)[0])
    if not m:
        return None
    owner, repo, ref, path = m.groups()
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"


def _sources(src: str) -> List[tuple]:
    """[(url, extra headers), ...] to try in order for one check."""
    out = []
    token = os.getenv("DB_CONFIG_GITHUB_TOKEN")
    api = _github_api_url(src) if token else None
    if api:   # fresh within ~1 min; raw.githubusercontent.com is CDN-cached up to 5 min
        out.append((api, {"Accept": "application/vnd.github.raw",
                          "Authorization": f"Bearer {token}",
                          "X-GitHub-Api-Version": "2022-11-28"}))
    out.append((src, {}))
    return out


def _download(src: str, etags: dict) -> Optional[dict]:
    """Fetch the encrypted blob. ``None`` = unchanged (HTTP 304).
    ``etags`` maps url → last ETag and is updated in place."""
    if not src.lower().startswith(("http://", "https://")):
        with open(src, "r", encoding="utf-8") as fh:      # local file / share
            return json.load(fh)

    import requests
    # Public internet (GitHub): DB_CONFIG_PROXY if set, else the machine's proxy
    # (requests reads HTTP(S)_PROXY / NO_PROXY, and on Windows the system proxy).
    # Only this download uses it, not the API calls.
    proxy = os.getenv("DB_CONFIG_PROXY")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    last_exc: Optional[Exception] = None
    for url, headers in _sources(src):
        h = dict(headers)
        if etags.get(url):
            h["If-None-Match"] = etags[url]
        try:
            resp = requests.get(url, headers=h, timeout=10, proxies=proxies)
            if resp.status_code == 304:
                return None
            resp.raise_for_status()
            blob = resp.json()
            if resp.headers.get("ETag"):
                etags[url] = resp.headers["ETag"]
            return blob
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            log.debug("config download from %s failed: %s", url, exc)
    raise last_exc or RuntimeError("no config source")


def _blob_hash(blob: dict) -> str:
    return hashlib.sha256(json.dumps(blob, sort_keys=True).encode("utf-8")).hexdigest()


def _save_cache(blob: dict) -> None:
    """Atomic write: a reader never sees a half-written file."""
    path = _cache_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(blob, fh)           # still encrypted — safe on disk
        # Windows refuses to replace a file another process is reading: retry.
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except OSError as exc:
        log.warning("could not write config cache %s: %s", path, exc)
        try:
            os.remove(tmp)
        except (OSError, UnboundLocalError):
            pass


def _load_cache() -> Optional[dict]:
    for attempt in range(10):
        try:
            with open(_cache_path(), "r", encoding="utf-8") as fh:
                return json.load(fh)
        except PermissionError:           # Windows: being replaced right now
            time.sleep(0.05 * (attempt + 1))
        except (OSError, ValueError):
            return None
    return None


# --------------------------------------------------------------------------- #
# state + background poller
# --------------------------------------------------------------------------- #

_lock = threading.RLock()
_state: dict = {"config": None, "hash": None, "etags": {}, "active": None,
                "checked_at": 0.0, "poller_pid": None, "last_check": None,
                "last_failure_check": -1e9,
                "last_error": None, "startup_error": None, "retry_pid": None}


def _validated(blob: dict) -> dict:
    cfg = decrypt_config(blob, _password() or "")
    if not isinstance(cfg.get("db_access"), dict):
        raise DiscoveryError("config has no 'db_access' section")
    return cfg


def _install(cfg: dict, blob: dict, source: str) -> None:
    """Swap in a new, already-validated config (caller holds ``_lock``)."""
    old = _state["config"]
    _state["config"], _state["hash"] = cfg, _blob_hash(blob)
    if old is not None and old.get("db_access") != cfg.get("db_access"):
        _state["active"] = None        # endpoints changed: re-check on next call
    if old is not None:
        log.info("DB config updated from %s (updated_at %s)", source, cfg.get("updated_at"))


def check_for_update() -> bool:
    """One poll: download if changed, validate, then replace. Returns True if
    a new config was installed. On ANY failure the current config is kept."""
    src = _config_url()
    _state["last_check"] = time.time()
    try:
        blob = _download(src, _state["etags"])
        if blob is None or _blob_hash(blob) == _state["hash"]:
            _state["last_error"] = None
            return False                               # not modified
        cfg = _validated(blob)                         # decrypt BEFORE replacing
    except Exception as exc:
        _state["last_error"] = f"{type(exc).__name__}: {exc}"
        log.warning("DB config check failed (%s); keeping current config", exc)
        return False
    with _lock:
        _install(cfg, blob, src)
    _save_cache(blob)
    _state["last_error"] = None
    return True


_check_lock = threading.Lock()


def _failure_check(wait: bool) -> bool:
    """Check GitHub for a new config because an endpoint failed.
    At most once per ``DB_CONFIG_FAILURE_CHECK_SECONDS`` (default 30) per
    process, so an outage does not turn into a flood of GitHub requests.
    ``wait=False`` skips if a check is already running."""
    if not _check_lock.acquire(blocking=wait):
        return False
    try:
        gap = float(os.getenv("DB_CONFIG_FAILURE_CHECK_SECONDS") or 30)
        if time.monotonic() - _state["last_failure_check"] < gap:
            return False
        _state["last_failure_check"] = time.monotonic()
        log.info("DB Access API endpoint failed; checking for a new DB config")
        return check_for_update()
    finally:
        _check_lock.release()


def _poll_seconds() -> float:
    v = os.getenv("DB_CONFIG_POLL_SECONDS")
    return float(v) if v not in (None, "") else 3600.0


def _poll_delay() -> float:
    """1 h + random 1..15 min by default, so apps never hit GitHub together."""
    jitter = float(os.getenv("DB_CONFIG_POLL_JITTER") or 900)
    return _poll_seconds() + random.uniform(min(60.0, jitter), jitter)


def _poll_loop() -> None:
    while True:
        time.sleep(_poll_delay())
        try:
            check_for_update()
        except Exception:                      # never let the thread die
            log.exception("DB config poller error")


def _ensure_poller() -> None:
    """Timed safety check (every 1 h + random 1-15 min; 0 turns it off).
    One daemon thread per process (restarted after fork, e.g. gunicorn workers)."""
    if _poll_seconds() <= 0 or _state["poller_pid"] == os.getpid():
        return
    _state["poller_pid"] = os.getpid()
    threading.Thread(target=_poll_loop, name="aicore-config-poller", daemon=True).start()


def _startup_attempts() -> int:
    return max(1, int(os.getenv("DB_CONFIG_STARTUP_ATTEMPTS") or 3))


def _startup_retry_seconds() -> float:
    return float(os.getenv("DB_CONFIG_STARTUP_RETRY_SECONDS") or 60)


def _fetch_and_install(src: str) -> None:
    """Download, decrypt, install, save the local copy (caller holds ``_lock``)."""
    blob = _download(src, _state["etags"])
    if blob is None:                       # 304 without a config? refetch
        _state["etags"].clear()
        blob = _download(src, _state["etags"])
    cfg = _validated(blob)
    _install(cfg, blob, src)
    _save_cache(blob)


def _use_cache() -> bool:
    """Install the last good local copy, if there is one that decrypts."""
    cached = _load_cache()
    if cached is None:
        return False
    try:
        cfg = _validated(cached)
    except Exception as exc:
        log.warning("local config copy %s is unusable (%s)", _cache_path(), exc)
        return False
    _install(cfg, cached, _cache_path())
    return True


def _startup_retry_loop() -> None:
    """No config yet: keep trying to download it in the background."""
    while _state["config"] is None:
        time.sleep(_startup_retry_seconds())
        src = _config_url()
        try:
            with _lock:
                if _state["config"] is None:
                    _fetch_and_install(src)
                    _state["startup_error"] = None
                    log.info("DB config downloaded from %s; DB calls work again", src)
            _ensure_poller()
        except Exception as exc:
            _state["startup_error"] = f"cannot load DB config from {src}: {exc}"
            log.warning("DB config still unavailable (%s); retrying in %.0fs",
                        exc, _startup_retry_seconds())


def _ensure_startup_retry() -> None:
    if _state["retry_pid"] == os.getpid():
        return
    _state["retry_pid"] = os.getpid()
    threading.Thread(target=_startup_retry_loop, name="aicore-config-startup",
                     daemon=True).start()


def load_config(force: bool = False) -> dict:
    """Return the current decrypted config.

    First call: download from ``GITHUB_CONFIGURATION_URL``; if that fails, use the last
    good local copy. After that GitHub is asked again when an endpoint fails
    (see ``report_failure``) and, as a safety net, every hour + random
    1-15 min (``DB_CONFIG_POLL_SECONDS`` / ``DB_CONFIG_POLL_JITTER``). A new config replaces the current one only after it downloaded
    AND decrypted fine. ``force=True`` checks for an update now."""
    _require()
    with _lock:
        if _state["config"] is None and _state["startup_error"]:
            # start-up already failed: refuse fast; the background thread retries
            _ensure_startup_retry()
            raise DiscoveryError(_state["startup_error"])
        if _state["config"] is None:
            src = _config_url()
            attempts = _startup_attempts()
            for n in range(1, attempts + 1):
                try:
                    _fetch_and_install(src)
                    break
                except Exception as exc:
                    if n == 1 and _use_cache():
                        log.warning("config download from %s failed (%s); using last good "
                                    "local copy %s until a new one downloads",
                                    src, exc, _cache_path())
                        break
                    if n == attempts:
                        _state["startup_error"] = (
                            f"cannot load DB config from {src} after {attempts} "
                            f"attempt(s) and no local copy exists: {exc}")
                        log.error("%s; DB calls will fail until it downloads",
                                  _state["startup_error"])
                        _ensure_startup_retry()
                        raise DiscoveryError(_state["startup_error"]) from exc
                    log.warning("config download from %s failed (attempt %d/%d: %s); "
                                "retrying in %.0fs", src, n, attempts, exc,
                                _startup_retry_seconds())
                    time.sleep(_startup_retry_seconds())
        elif force:
            check_for_update()
        _ensure_poller()
        return _state["config"]


def _location_id() -> Optional[str]:
    return (os.getenv("LOCATION_ID") or "").strip() or None


def _app_env() -> Optional[str]:
    return (os.getenv("APP_ENV") or "").strip().lower() or None



def _match_location(location: Any, locations: dict) -> Optional[str]:
    """Config key for ``location``: exact match, else numeric (``1`` == ``001``)."""
    if location is None or str(location).strip() == "":
        return None
    loc = str(location).strip()
    if loc in locations:
        return loc
    if loc.isdigit():
        for key in locations:
            if str(key).strip().isdigit() and int(key) == int(loc):
                return key
    return None


def candidate_endpoints(cfg: dict, location: Optional[str] = None,
                        environment: Optional[str] = None) -> List[dict]:
    """Ordered endpoints of ``environment`` (all if None): own location first,
    then the others (enabled only, by priority within each location;
    duplicate URLs dropped)."""
    env = (environment or "").strip().lower() or None
    locations = (cfg.get("db_access") or {}).get("locations") or {}
    loc = _match_location(location, locations)
    order = ([loc] if loc else []) + sorted(k for k in locations if k != loc)
    if location not in (None, "") and not loc:
        log.warning("LOCATION_ID=%s not in config; trying all locations", location)

    out, seen = [], set()
    for key in order:
        eps = (locations.get(key) or {}).get("endpoints") or []
        for ep in sorted(eps, key=lambda e: e.get("priority", 999)):
            url = str(ep.get("url") or "").rstrip("/")
            ep_env = str(ep.get("environment") or "").strip().lower() or None
            if not url or not ep.get("enabled", True) or url in seen:
                continue
            if env is not None and ep_env != env:
                continue
            seen.add(url)
            out.append({"location": key, "server": ep.get("server"), "url": url,
                        "environment": ep_env})
    if env is not None and not out:
        log.warning("no enabled DB Access API endpoint has environment %r", env)
    return out


def _probe(url: str, health_path: str, timeout: float) -> Optional[str]:
    """None if healthy, else a short reason."""
    import requests
    try:
        with requests.Session() as s:
            s.trust_env = os.getenv("DB_API_USE_PROXY", "0") == "1"   # internal hosts
            key = os.getenv("DB_ACCESS_KEY")
            if key:
                s.headers["X-API-Key"] = key
            resp = s.get(url + health_path, timeout=timeout, verify=ssl_verify())
        return None if resp.ok else f"HTTP {resp.status_code}"
    except requests.RequestException as exc:
        return f"{type(exc).__name__}: {exc}"[:200]


def resolve_base_url(force: bool = False) -> str:
    """Base URL of the first healthy DB Access API endpoint. If none is
    healthy, check GitHub for a new config once and try its endpoints."""
    tried: List[str] = []
    for attempt in range(2):
        before = _state["hash"]
        url = _try_endpoints(force, tried)
        if url:
            return url
        # Outside _lock: the check installs the new config under _lock.
        if attempt == 0 and not (_failure_check(wait=True) or _state["hash"] != before):
            break
    raise DiscoveryError(f"no healthy DB Access API endpoint (APP_ENV={_app_env()}):\n  "
                         + ("\n  ".join(tried) or "(config lists no enabled endpoints)"))


def _try_endpoints(force: bool, tried: List[str]) -> Optional[str]:
    with _lock:
        recent = time.monotonic() - _state["checked_at"] < _recheck_seconds()
        if _state["active"] and recent and not force:
            return _state["active"]

        cfg = load_config()
        dba = cfg["db_access"]
        health_path = dba.get("health_path") or _DEFAULT_HEALTH_PATH
        timeout = float(dba.get("timeout_seconds") or 5)
        tried.clear()
        for ep in candidate_endpoints(cfg, _location_id(), _app_env()):
            reason = _probe(ep["url"], health_path, timeout)
            if reason is None:
                if ep["url"] != _state["active"]:
                    log.info("DB Access API: using %s (%s, location %s, env %s)",
                             ep["url"], ep["server"], ep["location"], ep["environment"])
                _state["active"] = ep["url"]
                _state["checked_at"] = time.monotonic()
                return ep["url"]
            tried.append(f"{ep['server']} {ep['url']} → {reason}")
            log.warning("DB Access API %s unhealthy: %s", ep["url"], reason)

        _state["active"] = None
        return None


def report_failure(url: str) -> None:
    """A call to ``url`` failed at the network level: re-check endpoints on
    next use, and check GitHub for a new config in the background."""
    with _lock:
        if _state["active"] and _state["active"].rstrip("/") == url.rstrip("/"):
            log.warning("DB Access API %s failed; will re-check endpoints", url)
            _state["active"] = None
    if enabled() and _state["config"] is not None:
        threading.Thread(target=_failure_check, args=(False,),
                         name="aicore-config-check", daemon=True).start()


def _reset() -> None:  # tests
    with _lock:
        _state.update(config=None, hash=None, etags={}, active=None, checked_at=0.0,
                      last_check=None, last_error=None, last_failure_check=-1e9,
                      startup_error=None, retry_pid=None)


# --------------------------------------------------------------------------- #
# diagnostics:  python -m aicore --discovery
# --------------------------------------------------------------------------- #

def _main() -> int:
    from .env import load_env
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from .env import RequiredEnvMissingError
    try:
        _require()
    except RequiredEnvMissingError as exc:
        print(f"FAIL: {exc}")
        return 1
    try:
        cfg = load_config()
    except DiscoveryError as exc:
        print(f"FAIL: {exc}")
        return 1
    dba = cfg["db_access"]
    hp = dba.get("health_path") or _DEFAULT_HEALTH_PATH
    loc = _location_id()
    print(f"config: {_config_url()}  (updated_at {cfg.get('updated_at')})")
    print(f"source: {'GitHub API (token)' if os.getenv('DB_CONFIG_GITHUB_TOKEN') else 'raw URL'}"
          f"   re-check: on endpoint failure"
          + (f" + every {_poll_seconds():.0f}s" if _poll_seconds() > 0 else ""))
    env = _app_env()
    print(f"environment: {env or '(APP_ENV not set — all environments)'}   "
          f"location: {loc or '(not set — all locations)'}   verify SSL: {ssl_verify()}")
    for ep in candidate_endpoints(cfg, loc, env):
        reason = _probe(ep["url"], hp, float(dba.get("timeout_seconds") or 5))
        print(f"  [{ep['location']}] {ep['server']:<10} {ep['url']:<40} "
              f"{'OK' if reason is None else reason}")
    try:
        print(f"selected: {resolve_base_url(force=True)}")
        return 0
    except DiscoveryError as exc:
        print(f"FAIL: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
