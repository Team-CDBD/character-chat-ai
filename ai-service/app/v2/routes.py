"""HTTP form of api-ai.md (BE contract v2): ``/internal/ai/v2``.

| TS interface (api-ai.md)          | HTTP                                   | body                                      |
|-----------------------------------|----------------------------------------|-------------------------------------------|
| ``ReplyGenerator.generate``       | ``POST /internal/ai/v2/replies``       | ReplyInput → NDJSON stream of ReplyChunk  |
| ``MemoryAnalyzer.extract``        | ``POST /internal/ai/v2/memory-analyses`` | AnalysisInput → ``{candidates, usage}``  |
| ``Summarizer.summarize``          | ``POST /internal/ai/v2/summaries``     | SummarizeInput → ``{summary, coveredToSequence, usage}`` |

* Errors: non-2xx with ``{"error": "<ErrorName>", "message", "safety"?}``. Inside a started reply stream an error is
  the line ``{"type": "error", "error": "<ErrorName>", "message", "safety"?}``; the stream then ends without
  ``done``. Input that is blocked by the safety rules or does not fit the token budget fails before the stream
  starts (422). Unexpected exceptions on these paths are ``AiProviderError`` (502), never a bare 500.
* ``safety`` (done line, error line, 422 body): the crisis / abuse help notice and the output-block flag, shown by
  the BE outside the character's bubble. Absent when nothing applies.
* Cancel (``AbortSignal``): close the connection. The model call stops; nothing is stored, so nothing to undo.
* No database access: every call is self-contained.
"""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from app.services import Services
from app.v2 import analysis, reply, summary
from app.v2.errors import AiError, AiProviderError
from app.v2.schemas import (
    CONTRACT_VERSION,
    AnalysisInput,
    AnalysisResult,
    ErrorBody,
    ErrorChunk,
    ReplyInput,
    SummarizeInput,
    SummarizeResult,
    dump_wire,
)

log = logging.getLogger(__name__)
PREFIX = "/internal/ai/v2"
router = APIRouter(prefix=PREFIX, tags=["contract-v2"])


class AiUnauthorizedError(AiError):
    name = "AiUnauthorizedError"


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


def require_service_auth(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    tokens: list[str] = request.app.state.services.settings.service_tokens
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not supplied or not any(hmac.compare_digest(supplied, t) for t in tokens):
        raise AiUnauthorizedError("service token required")


ERRORS = {
    401: {"model": ErrorBody, "description": "AiUnauthorizedError"},
    422: {"model": ErrorBody, "description": "AiInvalidInputError | AiContentBlockedError"},
    502: {"model": ErrorBody, "description": "AiProviderError"},
    504: {"model": ErrorBody, "description": "AiTimeoutError"},
}


def _line(model) -> bytes:
    return (json.dumps(dump_wire(model), ensure_ascii=False) + "\n").encode()


@router.post(
    "/replies",
    dependencies=[Depends(require_service_auth)],
    responses={200: {"content": {"application/x-ndjson": {}},
                     "description": "One JSON object per line: delta* then done (or error)"}, **ERRORS},
)
async def create_reply(inp: ReplyInput, sv: ServicesDep) -> StreamingResponse:
    prepared = reply.prepare(sv, inp)  # safety input check and token budget: plain 422 before the stream starts
    sv.breaker.check()  # fail fast with a plain 502 while the provider circuit is open

    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in reply.generate(sv, inp, prepared):
                yield _line(chunk)
        except AiError as exc:
            yield _line(ErrorChunk(error=exc.name, message=exc.message, safety=exc.safety or prepared.notice))
        except Exception as exc:  # never leave the BE without a final line
            log.exception("reply %s failed", inp.requestId)
            err = AiProviderError(f"{type(exc).__name__}")
            yield _line(ErrorChunk(error=err.name, message=err.message, safety=prepared.notice))

    return StreamingResponse(body(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/memory-analyses", response_model=AnalysisResult, dependencies=[Depends(require_service_auth)],
             responses=ERRORS)
async def create_memory_analysis(inp: AnalysisInput, sv: ServicesDep) -> AnalysisResult:
    return await analysis.extract(sv, inp)


@router.post("/summaries", response_model=SummarizeResult, dependencies=[Depends(require_service_auth)],
             responses=ERRORS)
async def create_summary(inp: SummarizeInput, sv: ServicesDep) -> SummarizeResult:
    return await summary.summarize(sv, inp)


@router.get("/health")
async def health(sv: ServicesDep) -> dict[str, str]:
    """Liveness of the v2 path. Does not call the model or the database."""
    return {"status": "ok", "contractVersion": CONTRACT_VERSION, "provider": sv.provider.provider.name,
            "circuit": sv.breaker.state}


async def ai_error_handler(_: Request, exc: AiError) -> JSONResponse:
    body = ErrorBody(error=exc.name, message=exc.message, safety=exc.safety)
    return JSONResponse(dump_wire(body), status_code=exc.status)


async def unexpected_error_handler(request: Request, exc: Exception) -> Response:
    """Last resort: v2 callers always get the ``{error, message}`` shape (the exception is still logged)."""
    if not request.url.path.startswith(PREFIX):
        return PlainTextResponse("Internal Server Error", status_code=500)
    log.error("unexpected error on %s", request.url.path, exc_info=exc)
    body = ErrorBody(error="AiProviderError", message=f"internal error ({type(exc).__name__})")
    return JSONResponse(dump_wire(body), status_code=502)


async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    if not request.url.path.startswith(PREFIX):
        return await request_validation_exception_handler(request, exc)
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    message = f"{where}: {first.get('msg', 'invalid')}" if where else str(first.get("msg", "invalid request"))
    return JSONResponse(dump_wire(ErrorBody(error="AiInvalidInputError", message=message)), status_code=422)
