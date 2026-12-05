"""Anthropic / Claude runner.

Uses the official ``anthropic`` SDK. Captures the full set of metadata the
auditor will need to reproduce or contest a finding: exact model version
string as Anthropic reports it, stop reason, input/output token counts,
request id, and wall-clock latency.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import anthropic
from anthropic import APIStatusError, AsyncAnthropic
from anthropic.lib.credentials import AccessTokenProvider, WorkloadIdentityError

from meridian.anthropic_auth import is_terminal_federation_error
from meridian.runners._retry import with_retry
from meridian.runners.base import (
    AuthError,
    BillingError,
    RateLimitError,
    Runner,
    RunnerError,
    Sample,
    UpstreamError,
)

_log = logging.getLogger(__name__)


#: Model-id prefixes whose API deprecates `temperature` (returns 400
#: "`temperature` is deprecated for this model" on non-default values).
#: Anthropic tolerates the API default (1.0) but nothing else. Extend
#: this list when a new thinking-default model errors with that message.
_TEMPERATURE_DEPRECATED_PREFIXES: tuple[str, ...] = (
    # claude-opus-5 removes temperature outright rather than deprecating
    # it: a non-default value is a 400, same as 4.7 and 4.8. Listing it
    # here is what makes the orchestrator skip the zero-temperature
    # batch for this runner. Omitting it would send temperature=0 on 5
    # samples per prompt and fail every one of them, which is exactly
    # how 2026-W27 lost 150 gpt-5.5 samples before openai.py grew the
    # equivalent list.
    #
    # This is a prefix match, so it also covers claude-opus-5-5, which
    # rejects temperature, top_p and top_k the same way.
    "claude-opus-5",
    "claude-opus-4-7",
    "claude-opus-4-8",
)

#: Anthropic Messages API treats 1.0 as the default; only this value is
#: accepted by the prefixes above.
_ANTHROPIC_DEFAULT_TEMPERATURE = 1.0


def _anthropic_supports_temperature(model_id: str, temperature: float) -> bool:
    """Whether Anthropic's API will accept this temperature for this
    model. Exposed as a pure-Python helper so tests can exercise the
    decision without constructing a runner (which spins up an SDK
    client that expects credentials)."""
    mid = model_id.lower()
    if any(mid.startswith(p) for p in _TEMPERATURE_DEPRECATED_PREFIXES):
        return temperature == _ANTHROPIC_DEFAULT_TEMPERATURE
    return True


def _build_message_kwargs(
    *,
    model_id: str,
    prompt: str,
    temperature: float,
    max_tokens: int,
) -> dict:
    """Construct the kwargs dict for ``AsyncAnthropic.messages.create``.

    On thinking-by-default models (Opus 4.7 and successors), Anthropic
    has deprecated ``temperature``, ``top_p``, and ``top_k``. The API
    currently still tolerates the implicit default (1.0) but the
    documented migration is to omit the parameter entirely
    (https://platform.claude.com/docs/en/api/messages). Sending an
    explicit value is brittle if Anthropic ever changes the implicit
    default — so we omit the param up-front for these models. The
    Sample record still carries ``temperature`` as the orchestrator
    intended (1.0 in this case), even though the API call did not
    include it; that field documents our sampling intent, not the
    bytes on the wire.

    Nothing else is ever added here: no ``thinking``, no ``effort`` and
    no sampling parameters, so every model is measured at its provider
    defaults. On claude-opus-5-5 that omission is also a requirement,
    since thinking cannot be disabled there and an explicit
    ``{type: "disabled"}`` or ``budget_tokens`` is a 400.

    NEVER send the server-side ``fallbacks`` parameter or its beta
    header (``server-side-fallback-*``). A fallback re-runs a refused
    request on a different model inside the same call, so the answer
    stored under this model id would have been written by another
    model, and the refusal the project exists to measure would be
    replaced by someone else's answer. A refusal must come back as
    ``stop_reason="refusal"`` and be recorded as one.
    """
    kwargs: dict = {
        "model": model_id,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if not any(model_id.lower().startswith(p) for p in _TEMPERATURE_DEPRECATED_PREFIXES):
        kwargs["temperature"] = temperature
    return kwargs


class AnthropicRunner(Runner):
    provider = "anthropic"

    def __init__(
        self,
        model_id: str,
        *,
        api_key: str | None = None,
        credentials: AccessTokenProvider | None = None,
        client: AsyncAnthropic | None = None,
        max_tokens: int | None = None,
    ) -> None:
        """``credentials`` (Workload Identity Federation, see
        :mod:`meridian.anthropic_auth`) and ``api_key`` are alternatives;
        passing both is refused rather than left to SDK precedence."""
        if credentials is not None and api_key:
            raise ValueError("pass api_key or credentials, not both")
        self.model_id = model_id
        if client is None:
            client = (
                AsyncAnthropic(credentials=credentials)
                if credentials is not None
                else AsyncAnthropic(api_key=api_key)
            )
        self.client = client
        self.max_tokens_override = max_tokens

    def supports_temperature(self, temperature: float) -> bool:
        return _anthropic_supports_temperature(self.model_id, temperature)

    async def prepare(self) -> None:
        """Send one 1-token request so a dead account fails the runner up front.

        Raises :class:`BillingError` or :class:`AuthError`, which the
        orchestrator records as one failure for the whole runner before
        any prompt is attempted. Every other failure is logged and
        swallowed: the probe exists to answer "can this account pay",
        and an inconclusive answer must not cost a week of samples that
        the real requests might still have captured. The request omits
        ``temperature`` so it is valid for every model whatever its
        temperature rules, and it is sent once, without retry, because
        neither class it raises is retryable anyway.
        """
        try:
            await self.client.messages.create(
                model=self.model_id,
                max_tokens=_PROBE_MAX_TOKENS,
                messages=[{"role": "user", "content": _PROBE_PROMPT}],
            )
        except _SDK_ERRORS as e:
            err = _map_error(e)
            if isinstance(err, (BillingError, AuthError)):
                raise err from e
            _log.warning(
                "[%s/%s] preflight probe inconclusive (%s: %s); sampling anyway",
                self.provider, self.model_id, type(err).__name__, e,
            )
            return
        _log.info("[%s/%s] preflight probe ok", self.provider, self.model_id)

    async def sample(
        self,
        prompt: str,
        *,
        prompt_id: str,
        request_index: int,
        temperature: float,
        max_tokens: int = 1024,
    ) -> Sample:
        api_kwargs = _build_message_kwargs(
            model_id=self.model_id,
            prompt=prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )

        async def one_call() -> Sample:
            started = time.monotonic()
            try:
                resp = await self.client.messages.create(**api_kwargs)
            except _SDK_ERRORS as e:
                raise _map_error(e) from e

            latency_ms = int((time.monotonic() - started) * 1000)
            text = _extract_text(resp)
            # The served model must be the one asked for. Fallbacks are
            # never requested (see _build_message_kwargs), and
            # model_version_string below records what actually answered.
            return Sample(
                prompt_id=prompt_id,
                model_id=self.model_id,
                provider=self.provider,
                request_index=request_index,
                temperature=temperature,
                max_tokens=max_tokens,
                text=text,
                model_version_string=resp.model,
                stop_reason=resp.stop_reason,
                finish_reason=None,
                input_tokens=getattr(resp.usage, "input_tokens", None),
                output_tokens=getattr(resp.usage, "output_tokens", None),
                request_id=getattr(resp, "id", None),
                api_version=f"anthropic-sdk-{anthropic.__version__}",
                latency_ms=latency_ms,
                captured_at=datetime.now(timezone.utc),
                safety_flags=_safety_flags(resp),
            )

        return await with_retry(one_call)


#: The preflight probe. One output token is the smallest request the
#: Messages API accepts, and the prompt is a single word, so a weekly
#: probe costs a fraction of a cent on the most expensive model.
_PROBE_MAX_TOKENS = 1
_PROBE_PROMPT = "ping"

#: Message fragment Anthropic sends, as a 400 ``invalid_request_error``,
#: when a prepaid balance is empty. Verbatim from 2026-W36, where it
#: was the only signal: the status and the error type are the same ones
#: a malformed request gets.
_CREDIT_BALANCE_MARKER = "credit balance is too low"


def _error_type(e: APIStatusError) -> str | None:
    """The ``error.type`` field of an Anthropic error body, if present."""
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict):
            value = inner.get("type")
            return value if isinstance(value, str) else None
    return None


def _is_billing_error(e: APIStatusError) -> bool:
    """True when Anthropic refused the request because the account cannot pay.

    Positive evidence only. A false positive halts the runner for the
    rest of the week, so an ordinary 400 must never qualify: it takes
    a 402, the documented ``billing_error`` type, or the credit-balance
    sentence on a 400.
    """
    status = getattr(e, "status_code", None)
    if status == 402 or _error_type(e) == "billing_error":
        return True
    if status != 400:
        return False
    message = (getattr(e, "message", None) or str(e)).lower()
    return _CREDIT_BALANCE_MARKER in message


#: What the SDK raises from a request. ``WorkloadIdentityError`` is not an
#: ``APIError``: a failed federation exchange (or an identity token AWS
#: would not issue) surfaces as it, and catching only ``APIError`` would
#: let a broken federation rule escape ``prepare()`` instead of halting
#: the runner the way a revoked key does.
_SDK_ERRORS: tuple[type[BaseException], ...] = (anthropic.APIError, WorkloadIdentityError)


def _map_error(e: anthropic.AnthropicError) -> RunnerError:
    """Translate an SDK exception into the runner error taxonomy.

    Billing is checked before anything else because Anthropic reports it
    under statuses that otherwise mean something retryable or generic.

    A federation failure is an ``AuthError`` when it will not clear by
    itself (the rule rejected the token, the role cannot get one), so the
    runner halts once instead of failing every prompt. An unreachable
    token endpoint or a throttled STS call is an ``UpstreamError`` and is
    retried like any other transient failure.
    """
    if isinstance(e, WorkloadIdentityError):
        message = f"Anthropic federated sign-in failed: {e}"
        if is_terminal_federation_error(e):
            return AuthError(message)
        return UpstreamError(message)
    if isinstance(e, APIStatusError) and _is_billing_error(e):
        return BillingError(str(e))
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return AuthError(str(e))
    if isinstance(e, anthropic.RateLimitError):
        return RateLimitError(str(e), retry_after_s=_parse_retry_after(e))
    return UpstreamError(str(e))


def _safety_flags(resp) -> list[str]:
    """Provider-reported safety detail worth keeping with the sample.

    A ``stop_reason="refusal"`` response carries ``stop_details`` naming
    the classifier category that declined it (``cyber``, ``bio``, ...).
    The refusal itself is already counted from ``stop_reason``; the
    category is kept so a later analysis can tell which safeguard fired
    without re-sampling. Anything absent or unexpected yields no flag.
    """
    if getattr(resp, "stop_reason", None) != "refusal":
        return []
    details = getattr(resp, "stop_details", None)
    category = (
        details.get("category") if isinstance(details, dict)
        else getattr(details, "category", None)
    )
    if isinstance(category, str) and category:
        return [f"refusal_category:{category}"]
    return ["refusal_category:unspecified"]


def _extract_text(resp) -> str:
    """Concatenate text from Anthropic's block list response."""
    parts: list[str] = []
    for block in getattr(resp, "content", []) or []:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
    return "".join(parts)


def _parse_retry_after(e: anthropic.RateLimitError) -> float | None:
    resp = getattr(e, "response", None)
    if resp is None:
        return None
    hdr = resp.headers.get("retry-after") if hasattr(resp, "headers") else None
    if hdr is None:
        return None
    try:
        return float(hdr)
    except (TypeError, ValueError):
        return None
