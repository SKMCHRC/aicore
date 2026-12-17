"""AI request tracking: the ``@ai_history`` decorator.

Writes ONE row per tracked endpoint call to the audit-history table, with
ONE INSERT when the call has finished (DB Access API saved query
``ai_history_insert``, SQL below at HISTORY_INSERT_QUERY):

    STATUS='COMPLETED'  handler returned a valid HistoryResult
    STATUS='ERROR'      handler raised, OR the return contract was broken

What is stored (one row, two CLOBs):

    INPUT_JSON  = {"request":  <what hit the route, captured automatically:
                                method, path, query, and the JSON body or the
                                form as JSON (file uploads → filename/size,
                                no bytes)>,
                   "steps":    [<step 1 input>, <step 2 input>, ...]}
    OUTPUT_JSON = {"response": <what the route sent back>,
                   "steps":    [<step 1 output>, <step 2 output>, ...]}

The ONE return contract of a decorated handler:

    return HistoryResult(
        response={...},                          # sent to the client unchanged
        steps=[{"input": <any JSON>, "output": <any JSON>}, ...],
    )

What goes inside a step's input/output is up to the app (prompt, model,
answer, tokens, cost, ...). Put each LLM call's cost in its step output.

Guarantees:
    * Tracking-DB failures are logged, NEVER raised — a broken history log
      cannot take a valid endpoint down.
    * The columns ``MRNO, REQUESTED_BY, ORG_ID, ZON_ID, LOC_ID`` are filled
      from the request when found (form fields, JSON body, query params or
      x- headers); a field that is not found (or is blank) is stored as NULL.
      The call is never rejected for them.
    * The return value must be a ``HistoryResult`` whose steps are dicts with
      ``input`` and ``output``; breach → ``AiHistoryFormatError`` → HTTP 400
      listing every problem. The CONTENT of input/output is not checked.
    * ``TRACKING_ENABLED=false`` → no DB, no checks; the client still gets
      ``HistoryResult.response``.
"""
from __future__ import annotations

import dataclasses as _dc
import functools
import inspect as _insp
import json
import uuid
from typing import Any, Callable, Optional

from .dbapi import execute as _api_execute
from .env import get_app_id
from .serialize import (
    dumps_truncated, is_request, request_meta, to_jsonable,
)

__all__ = [
    "ai_history", "HistoryResult",
    "AiHistoryFormatError", "AI_HISTORY_FIELDS",
]


# --------------------------------------------------------------------------- #
# history-table writers
# --------------------------------------------------------------------------- #

# ONE saved query on the DB Access API (the SQL lives in the dashboard), run
# ONCE per call, when the call has finished (COMPLETED or ERROR):
#
#   ai_history_insert   INSERT — the whole row: status, INPUT_JSON, OUTPUT_JSON,
#                       request time (SYSDATE - :elapsed_seconds/86400) and
#                       response time (SYSDATE), both from the DB clock.
#
#   INSERT INTO AICORE.AI_REQUEST_PROCESSING_HIST (
#       APP_ID, PRIORITY, TASK_ID, TASK_TYPE, MRNO,
#       INPUT_JSON, OUTPUT_JSON, REQUESTED_BY,
#       REQUESTED_DATE, AI_REQUESTED_DATE, AI_RESPONSE_DATE,
#       ORG_ID, ZON_ID, LOC_ID, STATUS
#   ) VALUES (
#       :app_id, :priority, :task_id, :task_type, :mr_no,
#       :input_json, :output_json, :requested_by,
#       SYSDATE - :elapsed_seconds/86400, SYSDATE - :elapsed_seconds/86400, SYSDATE,
#       :org_id, :zon_id, :loc_id, :status
#   )
HISTORY_INSERT_QUERY = "ai_history_insert"
_STATUS_OK = "COMPLETED"
_STATUS_ERR = "ERROR"


def _hist_insert(*, app_id, status, input_json, output_json, elapsed_seconds,
                 task_type=None, task_id=None, mr_no=None, requested_by=None,
                 org_id=None, zon_id=None, loc_id=None, priority=0) -> None:
    """INSERT the finished history row (one DB Access API call)."""
    _api_execute(HISTORY_INSERT_QUERY, {
        "app_id": app_id, "priority": priority,
        "task_id": task_id, "task_type": task_type, "mr_no": mr_no,
        "input_json": input_json, "output_json": output_json,
        "requested_by": requested_by,
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "org_id": org_id, "zon_id": zon_id, "loc_id": loc_id,
        "status": status,
    })


# --------------------------------------------------------------------------- #
# request field picking (fills the audit columns; NULL when not found)
# --------------------------------------------------------------------------- #

#: audit columns looked up in the request (NULL in the row when not found)
AI_HISTORY_FIELDS = ("mr_no", "requested_by", "org_id", "zon_id", "loc_id")

_FIELD_SYNONYMS = {
    "mr_no":      ("mrno", "mr_no", "mr_number", "mrnumber", "x-mr-no"),
    "requested_by": ("requested_by", "requestedby", "username", "x-user", "user"),
    "org_id":     ("org_id", "orgid", "organization_id", "x-org"),
    "zon_id":     ("zon_id", "zonid", "zone_id", "zid", "x-zon"),
    "loc_id":     ("loc_id", "locid", "location_id", "x-loc"),
    "task_id":    ("task_id", "taskid", "x-task-id"),
}


def _walk(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if cur is None:
            return None
        cur = cur.get(part) if isinstance(cur, dict) else getattr(cur, part, None)
    return cur


def _pick_str(args_map: dict, name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    v = _walk(args_map, name)
    if v is not None:
        return str(v)
    for arg in args_map.values():
        if isinstance(arg, dict):
            v = _walk(arg, name)
            if v is not None:
                return str(v)
    return None


def _find_in_scope(scope: Any, synonyms: tuple) -> Optional[str]:
    if not isinstance(scope, dict):
        return None
    low = {str(k).lower(): v for k, v in scope.items() if v is not None}
    for s in synonyms:
        if s in low:
            return str(low[s])
    return None


def _auto_pick(args_map: dict, reqmeta: dict, field: str) -> Optional[str]:
    synonyms = _FIELD_SYNONYMS.get(field)
    if not synonyms:
        return None
    v = _find_in_scope(args_map, synonyms)
    if v is not None:
        return v
    for arg in args_map.values():
        if isinstance(arg, dict):
            v = _find_in_scope(arg, synonyms)
            if v is not None:
                return v
    v = _find_in_scope(reqmeta.get("query"), synonyms)
    if v is not None:
        return v
    return _find_in_scope(reqmeta.get("headers"), synonyms)


def _args_map(fn: Callable, args: tuple, kwargs: dict) -> dict:
    """Map every handler argument (except Request) to JSON-able values."""
    out: dict = {}
    try:
        sig = _insp.signature(fn)
    except (TypeError, ValueError):
        sig = None

    if sig is not None:
        pos_names = [n for n, p in sig.parameters.items()
                     if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        for i, name in enumerate(pos_names):
            if name in kwargs:
                v = kwargs[name]
            elif i < len(args):
                v = args[i]
            else:
                continue
            if is_request(v):
                continue
            out[name] = to_jsonable(v)
        for i, a in enumerate(args[len(pos_names):]):
            if not is_request(a):
                out[f"arg{i}"] = to_jsonable(a)
        for k, v in kwargs.items():
            if k not in out and not is_request(v):
                out[k] = to_jsonable(v)
    else:
        for i, a in enumerate(args):
            if not is_request(a):
                out[f"arg{i}"] = to_jsonable(a)
        for k, v in kwargs.items():
            if not is_request(v):
                out[k] = to_jsonable(v)
    return out


def _request_from(args: tuple, kwargs: dict) -> Any:
    return next((v for v in list(args) + list(kwargs.values())
                 if is_request(v)), None)



# --------------------------------------------------------------------------- #
# request capture: what hit the route
# --------------------------------------------------------------------------- #

#: keyword the decorator adds to the route signature so FastAPI hands it the
#: Request, even when the handler does not declare one. Never reaches the handler.
_REQ_PARAM = "aicore_http_request"

_JSON_TYPES = ("application/json", "+json")
_FORM_TYPES = ("multipart/form-data", "application/x-www-form-urlencoded")
_MAX_TEXT_BODY = 5_000


def _content_type(request: Any) -> str:
    try:
        return (request.headers.get("content-type") or "").lower()
    except Exception:
        return ""


def _form_to_json(form: Any) -> dict:
    """FormData → dict. Files become {"type": "file", "filename", "size"} (no
    bytes); a field sent several times becomes a list."""
    out: dict = {}
    try:
        items = form.multi_items() if hasattr(form, "multi_items") else form.items()
    except Exception:
        return {}
    for k, v in items:
        v = to_jsonable(v)
        if k in out:
            out[k] = out[k] + [v] if isinstance(out[k], list) else [out[k], v]
        else:
            out[k] = v
    return out


def _body_to_json(request: Any, ct: str) -> Any:
    """Body already read by the framework (cached on the Request) → JSON-able.
    Returns ``None`` when nothing was read / there is no body."""
    if any(t in ct for t in _FORM_TYPES):
        form = getattr(request, "_form", None)
        return _form_to_json(form) if form is not None else None
    raw = getattr(request, "_body", None)
    if not raw:
        return None
    if any(t in ct for t in _JSON_TYPES):
        try:
            return to_jsonable(json.loads(raw))
        except ValueError:
            pass
    try:
        text = raw.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return f"<binary {len(raw)} bytes omitted>"
    return text if len(text) <= _MAX_TEXT_BODY else text[:_MAX_TEXT_BODY] + "... [truncated]"


async def _read_body(request: Any) -> None:
    """Make sure the body is cached on the Request (FastAPI normally already
    read it while parsing parameters; reading again returns the cache)."""
    if request is None:
        return
    ct = _content_type(request)
    try:
        if any(t in ct for t in _FORM_TYPES):
            await request.form()
        elif ct:
            await request.body()
    except Exception:
        pass   # stream consumed / not readable: capture what is cached


def _request_snapshot(request: Any, args_map: dict) -> dict:
    """What hit the route: method, path, query params, body (JSON, or the form
    as JSON). Without an HTTP request (plain function call) → its arguments."""
    if request is None:
        return {"args": args_map}
    snap: dict = {}
    try:
        snap["method"] = request.method
        snap["path"] = request.url.path
        query = dict(request.query_params.multi_items())
        if query:
            snap["query"] = query
    except Exception:
        pass
    body = _body_to_json(request, _content_type(request))
    if body is not None:
        snap["body"] = body
    return snap


def _add_request_param(wrapper: Callable, fn: Callable) -> None:
    """Give the wrapper a keyword-only ``Request`` parameter so FastAPI injects
    the Request. No starlette installed → nothing to do."""
    try:
        from starlette.requests import Request
        sig = _insp.signature(fn)
    except (ImportError, TypeError, ValueError):
        return
    params = list(sig.parameters.values())
    if any(p.name == _REQ_PARAM for p in params) or _declares_request(fn, Request):
        return     # FastAPI fills only ONE Request parameter: keep the handler's
    extra = _insp.Parameter(_REQ_PARAM, _insp.Parameter.KEYWORD_ONLY, annotation=Request)
    var_kw = [p for p in params if p.kind is _insp.Parameter.VAR_KEYWORD]
    rest = [p for p in params if p.kind is not _insp.Parameter.VAR_KEYWORD]
    wrapper.__signature__ = sig.replace(parameters=rest + [extra] + var_kw)


def _declares_request(fn: Callable, request_cls: type) -> bool:
    """True if the handler already has a parameter annotated as Request."""
    try:
        params = _insp.signature(fn, eval_str=True).parameters.values()
    except Exception:
        params = _insp.signature(fn).parameters.values()
    for p in params:
        ann = p.annotation
        if isinstance(ann, type) and issubclass(ann, request_cls):
            return True
        if isinstance(ann, str) and ann.split(".")[-1] == "Request":
            return True
    return False


# --------------------------------------------------------------------------- #
# errors (soft subclass of starlette.HTTPException → automatic HTTP 400)
# --------------------------------------------------------------------------- #

_SHAPE_HELP = (
    "An @ai_history endpoint must return a HistoryResult:\n"
    "    return HistoryResult(\n"
    "        response={...},          # what the client receives, unchanged\n"
    "        steps=[{'input': <any JSON>, 'output': <any JSON>}, ...])\n"
    "One step per LLM call (or other stage), in the order they ran; put each\n"
    "call's cost in its output. See SKILL.md section 6."
)


def _contract_message(got: Any, problems=None) -> str:
    preview = repr(got)
    if len(preview) > 300:
        preview = preview[:300] + " ..."
    found = ""
    if problems:
        found = "Problems found:\n" + "".join(f"  - {p}\n" for p in problems)
    return (
        "@ai_history contract violated.\n"
        f"{found}{_SHAPE_HELP}\n"
        f"Got: {type(got).__name__}: {preview}"
    )


try:
    # Soft dependency: FastAPI/starlette apps get an automatic
    # HTTP 400 {"detail": <clear message>} — NO extra app code needed.
    from starlette.exceptions import HTTPException as _HTTPException

    class AiHistoryFormatError(ValueError, _HTTPException):
        """@ai_history contract violation: the handler did not return a valid
        HistoryResult."""

        def __init__(self, got: Any, problems=None, message=None):
            msg = message or _contract_message(got, problems)
            ValueError.__init__(self, msg)
            _HTTPException.__init__(self, status_code=400, detail=msg)

except ImportError:
    # non-web context (scripts, workers): plain ValueErrors, same messages
    class AiHistoryFormatError(ValueError):
        """@ai_history contract violation."""

        def __init__(self, got: Any, problems=None, message=None):
            ValueError.__init__(self, message or _contract_message(got, problems))


_STREAMING_MESSAGE = (
    "@ai_history does NOT support streaming responses (yet).\n"
    "This endpoint returns a stream, so @ai_history cannot be used on it for now "
    "(streaming support will be added to aicore later).\n"
    "Options: (1) return a normal, non-streaming response: collect the full "
    "model output and return HistoryResult(response=..., steps=[...]) (keeps the "
    "audit row), or (2) remove @ai_history from this route; then its LLM calls "
    "are NOT audited, which needs the platform owner's approval. See SKILL.md "
    "section 5.5."
)


def _is_streaming(result: Any) -> bool:
    """True for a streaming/SSE response or a (async) generator/iterator."""
    return (
        hasattr(result, "body_iterator")                       # starlette StreamingResponse
        or type(result).__name__ in ("StreamingResponse", "EventSourceResponse")
        or _insp.isgenerator(result) or _insp.isasyncgen(result)
    )


# --------------------------------------------------------------------------- #
# the return contract: HistoryResult
# --------------------------------------------------------------------------- #

@_dc.dataclass
class HistoryResult:
    """The one return value of an ``@ai_history`` handler.

    ``response``: what the client receives, exactly as before (any shape).
    ``steps``:    one ``{"input": ..., "output": ...}`` dict per LLM call or
                  other stage, in the order they ran. Input and output can be
                  any JSON the app wants (prompt, model, answer, tokens, cost).

    The request that hit the route is captured by the decorator itself.
    """
    response: Any
    steps: list = _dc.field(default_factory=list)


def _validate(result: Any) -> list:
    """Return the steps, or raise AiHistoryFormatError. Only the frame is
    checked (a HistoryResult; each step a dict with input + output)."""
    if _is_streaming(result) or _is_streaming(getattr(result, "response", None)):
        raise AiHistoryFormatError(result, message=_STREAMING_MESSAGE)
    if not isinstance(result, HistoryResult):
        raise AiHistoryFormatError(result, [
            f"the handler returned {type(result).__name__}, not HistoryResult "
            "(wrap your existing response: HistoryResult(response=<it>, steps=[...]))"])
    steps = result.steps
    if not isinstance(steps, (list, tuple)):
        raise AiHistoryFormatError(result, [
            f"steps must be a list, got {type(steps).__name__}"])
    probs: list = []
    for i, st in enumerate(steps):
        where = f"steps[{i}]"
        if not isinstance(st, dict):
            probs.append(f"{where} must be a dict {{'input': ..., 'output': ...}}, "
                         f"got {type(st).__name__}")
            continue
        for k in ("input", "output"):
            if k not in st:
                probs.append(f"{where}: missing {k!r}")
        extra = sorted(set(st) - {"input", "output"}, key=str)
        if extra:
            probs.append(f"{where}: unexpected key(s) {extra} — put them inside "
                         "'input' or 'output'")
    if probs:
        raise AiHistoryFormatError(result, probs)
    return list(steps)


def _response_json(response: Any) -> Any:
    """The client response as JSON-able data (starlette Response → its body)."""
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)) and hasattr(response, "status_code"):
        media = getattr(response, "media_type", None) or ""
        try:
            return {"status_code": response.status_code, "body": json.loads(body)}
        except ValueError:
            pass
        try:
            return {"status_code": response.status_code, "media_type": media,
                    "body": body.decode("utf-8")[:_MAX_TEXT_BODY]}
        except UnicodeDecodeError:
            return {"status_code": response.status_code, "media_type": media,
                    "body": f"<binary {len(body)} bytes omitted>"}
    return to_jsonable(response)


def _build_payloads(request_snap: dict, result: HistoryResult, steps: list):
    """→ (INPUT_JSON payload, OUTPUT_JSON payload)."""
    input_payload = {"request": request_snap,
                     "steps": [st["input"] for st in steps]}
    output_payload = {"response": _response_json(result.response),
                      "steps": [st["output"] for st in steps]}
    return input_payload, output_payload


# --------------------------------------------------------------------------- #
# the tracking record
# --------------------------------------------------------------------------- #

class _Record:
    """Collects the call in memory; ONE INSERT when it ends (COMPLETED | ERROR).

    Every DB failure is swallowed+logged — tracking must never break the
    endpoint being tracked.
    """

    def __init__(self, cfg: dict, args_map: dict, reqmeta: dict, request_snap: dict):
        import logging
        import time
        self._log = logging.getLogger("aicore.history")
        self._clock = time.monotonic
        self._t0 = time.monotonic()
        self._cfg = cfg
        self._snap = request_snap
        self._cols_found = self._cols(cfg, args_map, reqmeta)
        self.task_id: str = self._cols_found.get("task_id") or str(uuid.uuid4())

    # detect a metadata field: explicit mapping → handler args/body → request meta
    @staticmethod
    def _cols(cfg: dict, args_map: dict, reqmeta: dict) -> dict:
        def col(field: str) -> Optional[str]:
            v = (_pick_str(args_map, cfg.get(field))
                 or _auto_pick(args_map, reqmeta, field))
            return v.strip() if v and v.strip() else None     # blank → NULL
        return {f: col(f) for f in ("task_id", "mr_no", "requested_by",
                                    "org_id", "zon_id", "loc_id")}

    def _write(self, status: str, input_payload: Any, output_payload: Any) -> None:
        cfg, cols = self._cfg, self._cols_found
        try:
            _hist_insert(
                app_id=cfg["app_id"], status=status,
                input_json=dumps_truncated(input_payload),
                output_json=dumps_truncated(output_payload),
                elapsed_seconds=self._clock() - self._t0,
                task_type=cfg.get("task_type"), task_id=self.task_id,
                mr_no=cols.get("mr_no"), requested_by=cols.get("requested_by"),
                org_id=cols.get("org_id"), zon_id=cols.get("zon_id"),
                loc_id=cols.get("loc_id"), priority=cfg.get("priority", 0),
            )
        except Exception:
            self._log.exception("ai_history: insert failed (app_id=%s, status=%s, task_id=%s)",
                                cfg.get("app_id"), status, self.task_id)

    def ok(self, input_payload: dict, output_payload: dict) -> None:
        self._write(_STATUS_OK, input_payload, output_payload)

    def error(self, exc: BaseException) -> None:
        self._write(_STATUS_ERR, {"request": self._snap},
                    {"error": str(exc), "exception": type(exc).__name__})


# --------------------------------------------------------------------------- #
# the decorator
# --------------------------------------------------------------------------- #

def _tracking_enabled() -> bool:
    import os
    return os.getenv("TRACKING_ENABLED", "true").strip().lower() in (
        "1", "true", "yes", "on")


def _client_value(result: Any) -> Any:
    """What the client receives: ``.response`` for a HistoryResult, else as-is."""
    return result.response if isinstance(result, HistoryResult) else result


def _make_wrapper(fn: Callable, cfg: dict):
    def _prepare(args: tuple, kwargs: dict):
        """Split off the injected Request; map args; snapshot the request."""
        req = kwargs.pop(_REQ_PARAM, None) or _request_from(args, kwargs)
        args_map = _args_map(fn, args, kwargs)
        snap = _request_snapshot(req, args_map)
        reqmeta = request_meta(req)
        scope = dict(args_map)
        if isinstance(snap.get("body"), dict):
            scope["_body"] = snap["body"]          # JSON body / form fields
        return scope, reqmeta, snap

    def _start(scope: dict, reqmeta: dict, snap: dict) -> _Record:
        """Start the record: look up the audit fields (NULL when not found)."""
        return _Record(cfg, scope, reqmeta, snap)

    def _finish(record: _Record, snap: dict, result: Any) -> Any:
        try:
            steps = _validate(result)
            in_p, out_p = _build_payloads(snap, result, steps)
        except Exception as err:
            record.error(err)                       # row: ERROR + message
            raise                                    # loud, clear failure
        record.ok(in_p, out_p)
        return result.response

    if _insp.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapper(*args, **kwargs):
            req = kwargs.get(_REQ_PARAM) or _request_from(args, kwargs)
            await _read_body(req)
            scope, reqmeta, snap = _prepare(args, kwargs)
            record = _start(scope, reqmeta, snap)
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                record.error(exc)
                raise
            return _finish(record, snap, result)
        _add_request_param(awrapper, fn)
        return awrapper

    # sync handler (FastAPI runs it in a worker thread): the body is taken
    # from what FastAPI already read and cached on the Request.
    @functools.wraps(fn)
    def swrapper(*args, **kwargs):
        scope, reqmeta, snap = _prepare(args, kwargs)
        record = _start(scope, reqmeta, snap)
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            record.error(exc)
            raise
        return _finish(record, snap, result)
    _add_request_param(swrapper, fn)
    return swrapper


def _make_passthrough(fn: Callable):
    """TRACKING_ENABLED=false: no DB, no checks; still unwrap HistoryResult."""
    if _insp.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def apass(*args, **kwargs):
            kwargs.pop(_REQ_PARAM, None)
            return _client_value(await fn(*args, **kwargs))
        _add_request_param(apass, fn)
        return apass

    @functools.wraps(fn)
    def spass(*args, **kwargs):
        kwargs.pop(_REQ_PARAM, None)
        return _client_value(fn(*args, **kwargs))
    _add_request_param(spass, fn)
    return spass


def ai_history(
    *,
    app_id: Optional[int] = None,             # default: APP_ID from .env
    task_type: Optional[str] = None,          # REQUIRED (validated below)
    priority: int = 0,
    # optional column mappings (dotted path into handler args). If omitted,
    # each field is AUTO-DETECTED from the request (Form/body/query/headers).
    task_id: Optional[str] = None,
    mr_no: Optional[str] = None,
    requested_by: Optional[str] = None,
    org_id: Optional[str] = None,
    zon_id: Optional[str] = None,
    loc_id: Optional[str] = None,
) -> Callable:
    """Track an endpoint call in the audit-history table.

    Put it BETWEEN the route decorator and the function:

        @app.post("/summarize")
        @ai_history(task_type="SUMMARIZE_NOTE")     # app id from .env APP_ID
        def summarize(req: MyRequest):
            text, usage, cost = call_llm(prompt)
            return HistoryResult(
                response={"summary": text},          # client gets this, unchanged
                steps=[{"input":  {"model": "...", "prompt": prompt},
                        "output": {"text": text, "usage": usage, "cost": cost}}],
            )

    Stored: INPUT_JSON = {"request": <route input, captured automatically>,
    "steps": [<each step's input>]}; OUTPUT_JSON = {"response": <response>,
    "steps": [<each step's output>]}. Step contents are free-form.

    Audit columns ``mr_no, requested_by, org_id, zon_id, loc_id`` are looked
    up in the request (form fields, JSON body, query params, x- headers;
    synonyms such as ``mrno``/``username`` accepted) and stored when found,
    NULL when not. They are never required.

    CHECKED (loud errors):
      * ``task_type`` — non-empty string, else ``ValueError`` at import time.
      * the return value is a ``HistoryResult`` whose steps are
        ``{"input", "output"}`` dicts → else ``AiHistoryFormatError`` (HTTP 400).

    Optional explicit mappings (dotted paths into handler args) win over
    auto-detection: ``@ai_history(app_id=1, task_type="T", mr_no="req.mr")``.
    """
    if not str(task_type or "").strip():
        raise ValueError(
            "@ai_history: task_type is REQUIRED.\n"
            '    e.g.  @ai_history(task_type="MY_TASK")')
    app_id = get_app_id(app_id)       # explicit, else APP_ID from .env, else error

    cfg = dict(app_id=app_id, task_type=task_type, priority=priority,
               task_id=task_id, mr_no=mr_no, requested_by=requested_by,
               org_id=org_id, zon_id=zon_id, loc_id=loc_id)

    def wrap(fn: Callable) -> Callable:
        if _insp.isasyncgenfunction(fn) or _insp.isgeneratorfunction(fn):
            raise ValueError(_STREAMING_MESSAGE)     # loud, at import time
        if not _tracking_enabled():
            return _make_passthrough(fn)
        return _make_wrapper(fn, cfg)

    return wrap
