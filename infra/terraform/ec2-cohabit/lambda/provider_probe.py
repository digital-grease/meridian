"""Provider probe: page on Sunday when Monday's run could not pay.

Why this exists
---------------
Anthropic credit is prepaid and auto-reload is deliberately off. When
the balance runs out nothing announces it: the account simply starts
answering every request with a 400 whose only distinguishing feature is
the sentence "credit balance is too low". 2026-W36 and 2026-W38 were
both lost that way. The weekly run sampled nothing from the affected
runners, the loss was only visible after the fact, and by then the week
could not be recovered, because a sample taken Thursday is not a Monday
sample and the project does not backfill.

The pipeline's own preflight (``prepare()`` in meridian/runners) catches
the same condition, but only at 09:00 UTC on the Monday itself, which
is the moment it stops being fixable. This function asks the identical
question roughly 21 hours earlier, when topping up is still a five
minute job.

What it does
------------
One minimal real request per target, every commercial model in the
weekly roster plus the stance classifier. A target whose ``last_week``
is before the coming run's label is retired and skipped entirely, so a
model that has left the roster on schedule never pages; one before its
``first_week`` is still probed, so a new model's access is proven
before its first run.

Credentials
-----------
OpenAI always uses the SSM-held key the instance uses. Anthropic has
two paths, chosen by the function's environment:

  API key       The default: the SSM-held key, sent as ``x-api-key``.
  Federation    When ANTHROPIC_FEDERATION_RULE_ID and
                ANTHROPIC_ORGANIZATION_ID are set (Terraform sets them
                from var.anthropic_federation), Workload Identity
                Federation replaces the key. The function asks STS for
                an AWS-signed JWT naming its role, exchanges it at
                Anthropic's /v1/oauth/token for a short-lived access
                token, and sends that as ``Authorization: Bearer``. The
                SSM key is not read. One exchange serves every Anthropic
                target in an invocation; each exchange uses a new JWT,
                because Anthropic accepts a JWT only once.

The probe has its own federation rule, matched to its own role, so a
federated pass proves the organization, workspace, service account,
credit and the AWS account's federation setting. It does not prove the
instance's rule or the instance role's STS grant.

Each answer is sorted into exactly one status:

  OK            2xx. The credential authenticates, the account can pay,
                the model is served.
  BILLING       The account cannot pay. Top up before Monday.
  AUTH          The credential was rejected: the key, or its SSM
                parameter is gone; under federation, the token exchange
                was refused or the AWS account's outbound web identity
                federation is switched off.
  MODEL-GONE    The provider no longer serves this model id.
  INCONCLUSIVE  Anything else: a timeout, a 5xx that survived the one
                retry, an unfamiliar 400, or a credential this function
                could not obtain because of its own grants. Worth a
                look, not a page.

The billing rules mirror ``_is_billing_error`` in
meridian/runners/anthropic.py and meridian/runners/openai.py. They are
copied rather than imported because this file ships alone in a zip and
cannot import the meridian package. Keep the two in step: the probe is
only useful if it calls the same failure by the same name the runner
will on Monday.

What it does not do
-------------------
It does not touch EC2. The instance stays stopped; this runs entirely
inside Lambda and costs a fraction of a cent per week in tokens.

It does not prove Monday will succeed. Credit can still run out between
Sunday noon and Monday morning if the balance is close to the edge, and
the probe spends almost none of it. A probe that passes with a balance
of a few dollars is a false comfort, which is why the runbook says to
keep a week's worth of headroom rather than to trust a green Sunday.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

import boto3

_log = logging.getLogger()
_log.setLevel(logging.INFO)

ssm = boto3.client("ssm")
sns = boto3.client("sns")

SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
ANTHROPIC_KEY_PARAM = os.environ["ANTHROPIC_KEY_PARAM"]
OPENAI_KEY_PARAM = os.environ["OPENAI_KEY_PARAM"]

#: Per-request socket timeout. Thirty seconds is generous for a 16 token
#: completion; anything slower than that on a Sunday is reported as
#: INCONCLUSIVE rather than waited out.
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("REQUEST_TIMEOUT_SECONDS", "30"))

#: Cap on any single backoff, including one a Retry-After header asks
#: for. The function has one retry per target and a fixed timeout, so a
#: provider asking for a minute's patience is answered INCONCLUSIVE
#: rather than obeyed.
MAX_BACKOFF_SECONDS = 10.0
DEFAULT_BACKOFF_SECONDS = 2.0

#: Large enough that no model rejects it as too small, small enough that
#: the probe costs nothing. claude-opus-5 runs adaptive thinking when
#: ``thinking`` is omitted, and on claude-opus-5-5 thinking cannot be
#: disabled at all; either may spend all 16 on reasoning, which still
#: comes back 200, and 200 is the only thing being asked. Should a model
#: ever reject a cap this small, that is a 400 and so INCONCLUSIVE (a
#: WARN), never a page.
PROBE_MAX_TOKENS = 16
PROBE_PROMPT = "ping"

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"

#: Workload Identity Federation. The audience is the value the
#: federation rule matches on; the JWT lifetime only bounds the minted
#: token (at most twice the JWT's remaining life), and 15 minutes is
#: more than one probe run needs.
ANTHROPIC_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
FEDERATION_AUDIENCE = "https://api.anthropic.com"
FEDERATION_SIGNING_ALGORITHM = "RS256"
FEDERATION_JWT_SECONDS = 900
_JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"

#: Re-exchange when the cached access token has less than this left.
#: A run takes minutes and a minted token normally lives 600 s, so this
#: only matters for a rule configured with a very short lifetime.
FEDERATION_REFRESH_MARGIN_SECONDS = 60.0

#: STS serves GetWebIdentityToken from regional endpoints only. Lambda
#: always sets AWS_REGION; the fallback is the project's region.
STS_REGION = os.environ.get("AWS_REGION") or "us-east-2"

OK = "OK"
BILLING = "BILLING"
AUTH = "AUTH"
MODEL_GONE = "MODEL-GONE"
INCONCLUSIVE = "INCONCLUSIVE"

#: Statuses that page. Order is severity, and is also the order the
#: subject line lists them in.
PAGE_STATUSES = (BILLING, AUTH, MODEL_GONE)
STATUS_ORDER = (*PAGE_STATUSES, INCONCLUSIVE)

#: Mirrors _CREDIT_BALANCE_MARKER in meridian/runners/anthropic.py.
_ANTHROPIC_CREDIT_MARKER = "credit balance is too low"

#: Mirrors _BILLING_CODES in meridian/runners/openai.py.
_OPENAI_BILLING_CODES = frozenset(
    {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active"}
)

#: Mirrors _COMPLETION_TOKENS_PREFIXES in meridian/runners/openai.py:
#: GPT-5, GPT-6 and the o-series reject ``max_tokens`` and need
#: ``max_completion_tokens``.
_OPENAI_COMPLETION_TOKENS_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")

#: Mirrors _ISO_WEEK_RE in meridian/config.py. Zero-padded labels compare
#: correctly as strings, which the first/last week bounds rely on.
_ISO_WEEK_RE = re.compile(r"^\d{4}-W(0[1-9]|[1-4]\d|5[0-3])$")

_SUPPORTED_PROVIDERS = ("anthropic", "openai")


def _load_targets(raw: str) -> list[dict]:
    """Parse and check PROBE_TARGETS at import time.

    A malformed list fails the cold start, which raises Errors and pages
    through meridian-provider-probe-errors. That is the right outcome:
    a probe quietly checking nothing is worse than one that is visibly
    broken.
    """
    targets = json.loads(raw)
    if not isinstance(targets, list) or not targets:
        raise ValueError("PROBE_TARGETS must be a non-empty JSON list")
    for t in targets:
        if t.get("provider") not in _SUPPORTED_PROVIDERS:
            raise ValueError(f"unsupported provider in PROBE_TARGETS: {t!r}")
        if not t.get("model_id"):
            raise ValueError(f"PROBE_TARGETS entry has no model_id: {t!r}")
        # Terraform's optional() attributes arrive as JSON null when unset.
        for bound in ("first_week", "last_week"):
            value = t.get(bound)
            if value is not None and not (
                isinstance(value, str) and _ISO_WEEK_RE.match(value)
            ):
                raise ValueError(f"PROBE_TARGETS {bound} is not an ISO week label: {t!r}")
        if t.get("first_week") and t.get("last_week") and t["first_week"] > t["last_week"]:
            raise ValueError(f"PROBE_TARGETS first_week is after last_week: {t!r}")
    return targets


TARGETS = _load_targets(os.environ["PROBE_TARGETS"])


def _load_federation() -> dict | None:
    """Read the Anthropic federation settings, or None for the key path.

    Terraform adds these variables only when var.anthropic_federation is
    set, and drops empty values, so absent and empty both mean unset. A
    rule without an organization (or the reverse) is a broken
    configuration, not a request for the key path: falling back would
    test a credential Monday's run no longer uses. It fails the cold
    start, which pages through meridian-provider-probe-errors.
    """
    rule = os.environ.get("ANTHROPIC_FEDERATION_RULE_ID", "").strip()
    org = os.environ.get("ANTHROPIC_ORGANIZATION_ID", "").strip()
    if not rule and not org:
        return None
    if not (rule and org):
        raise ValueError(
            "ANTHROPIC_FEDERATION_RULE_ID and ANTHROPIC_ORGANIZATION_ID must be set together"
        )
    out = {"federation_rule_id": rule, "organization_id": org}
    for env_name, field in (
        ("ANTHROPIC_SERVICE_ACCOUNT_ID", "service_account_id"),
        ("ANTHROPIC_WORKSPACE_ID", "workspace_id"),
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            out[field] = value
    return out


FEDERATION = _load_federation()

# Indirection so tests can run the retry path without sleeping, and
# step the clock for the token-refresh path.
_sleep = time.sleep
_monotonic = time.monotonic


# ---------- Secrets -----------------------------------------------------


def _key_param(provider: str) -> str:
    return ANTHROPIC_KEY_PARAM if provider == "anthropic" else OPENAI_KEY_PARAM


def _read_key(provider: str) -> tuple[str | None, str | None, str | None]:
    """Return ``(key, failure_status, failure_message)`` for a provider.

    A deleted parameter is AUTH: Monday's run would have no key either,
    so it is the same emergency as a revoked one. Any other SSM failure
    (most plausibly AccessDenied on this function's own role) is
    INCONCLUSIVE, because it says something about the probe rather than
    about the credential. The handler flags it ``credential_failure:
    ssm`` so the email points at the IAM grant instead of at the
    provider.
    """
    name = _key_param(provider)
    try:
        resp = ssm.get_parameter(Name=name, WithDecryption=True)
    except Exception as e:  # noqa: BLE001 - reported per target, never raised
        code = getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__
        status = AUTH if code == "ParameterNotFound" else INCONCLUSIVE
        return None, status, f"could not read SSM parameter {name} ({code})"
    value = (resp.get("Parameter") or {}).get("Value") or ""
    if not value.strip():
        return None, AUTH, f"SSM parameter {name} is empty"
    return value.strip(), None, None


# ---------- Federation --------------------------------------------------

#: Kinds of credential failure that are about this function or the path
#: to the provider rather than the credential itself. Each gets its own
#: advice in the email, because the generic "re-run the probe" would
#: point away from the fault.
CRED_SSM = "ssm"  # the SSM key could not be read
CRED_STS = "sts"  # STS would not issue this role a JWT
CRED_EXCHANGE = "exchange"  # Anthropic's token endpoint did not answer usefully

_STS_FEDERATION_DISABLED = "OutboundWebIdentityFederationDisabled"

_sts_client = None


def _sts():
    """Created on first use, so the key path never builds an STS client."""
    global _sts_client
    if _sts_client is None:
        _sts_client = boto3.client("sts", region_name=STS_REGION)
    return _sts_client


def _web_identity_token() -> tuple[str | None, str | None, str | None]:
    """Return ``(jwt, failure_status, failure_message)``.

    A fresh token on every call: Anthropic accepts a JWT only once, so a
    retried exchange must never resend the one already tried.

    The account-level switch being off is AUTH, because it is not this
    function's problem: the instance's role gets the same refusal, so
    Monday's run cannot authenticate either. Everything else (this
    role's grant, an old boto3, the network) is INCONCLUSIVE and flagged
    so the email points at the grant.
    """
    try:
        client = _sts()
        fetch = getattr(client, "get_web_identity_token", None)
        if fetch is None:
            version = getattr(boto3, "__version__", "unknown")
            return None, INCONCLUSIVE, (
                f"this Lambda runtime's boto3 ({version}) has no GetWebIdentityToken; "
                "ship a newer boto3 in the function's zip"
            )
        resp = fetch(
            Audience=[FEDERATION_AUDIENCE],
            SigningAlgorithm=FEDERATION_SIGNING_ALGORITHM,
            DurationSeconds=FEDERATION_JWT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 - reported per target, never raised
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code") or type(e).__name__
        if _STS_FEDERATION_DISABLED in code:
            return None, AUTH, (
                f"STS GetWebIdentityToken refused ({code}): outbound web identity "
                "federation is off for this AWS account"
            )
        return None, INCONCLUSIVE, f"STS GetWebIdentityToken failed ({code})"
    jwt = (resp or {}).get("WebIdentityToken") or ""
    if not jwt.strip():
        return None, INCONCLUSIVE, "STS GetWebIdentityToken returned no token"
    return jwt.strip(), None, None


def _exchange_request(jwt: str) -> urllib.request.Request:
    body = {
        "grant_type": _JWT_BEARER_GRANT,
        "assertion": jwt,
        **FEDERATION,
    }
    return urllib.request.Request(
        ANTHROPIC_TOKEN_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )


def _exchange() -> tuple[str | None, float, str | None, str | None, str | None]:
    """One federated sign-in.

    Returns ``(access_token, expires_in, failure_status, failure_message,
    failure_kind)``. At most two exchanges, each with its own JWT: one,
    plus one retry when the endpoint was unreachable, rate limited or
    answered 5xx.

    A 400, 401 or 403 is AUTH. The 401 body is deliberately opaque
    ("Authentication failed"); the reason it was refused is only in the
    Claude Console's Workload identity authentication history, which is
    what the message says.
    """
    rule = FEDERATION["federation_rule_id"]
    attempts = 0
    while True:
        attempts += 1
        jwt, status, message = _web_identity_token()
        if jwt is None:
            return None, 0.0, status, message, CRED_STS
        http_status, body, text, retry_after = _send(_exchange_request(jwt), read_body=True)
        if http_status is not None and 200 <= http_status < 300:
            break
        if _retryable(http_status) and attempts == 1:
            _sleep(_backoff(retry_after))
            continue
        _, _, err_message = _error_fields(body)
        detail = _sanitize(err_message or text, (jwt,))
        if http_status in (400, 401, 403):
            return None, 0.0, AUTH, (
                f"federation rule {rule} refused the token exchange (HTTP {http_status}: "
                f"{detail}); the reason is in the Claude Console's Workload identity "
                "authentication history"
            ), None
        where = f"HTTP {http_status}" if http_status is not None else "no response"
        return None, 0.0, INCONCLUSIVE, (
            f"token exchange for federation rule {rule} did not complete ({where}: {detail})"
        ), CRED_EXCHANGE

    # A 2xx: _send does not read the body of a success, so read it here.
    token, expires_in = _parse_token(text)
    if not token:
        return None, 0.0, INCONCLUSIVE, (
            f"token exchange for federation rule {rule} returned no access_token"
        ), CRED_EXCHANGE
    return token, expires_in, None, None, None


def _parse_token(text: str) -> tuple[str | None, float]:
    try:
        body = json.loads(text) if text else {}
    except ValueError:
        return None, 0.0
    if not isinstance(body, dict):
        return None, 0.0
    token = body.get("access_token")
    if not isinstance(token, str) or not token.strip():
        return None, 0.0
    try:
        expires_in = float(body.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0.0
    return token.strip(), expires_in


class _FederatedBearer:
    """The Anthropic access token for one invocation.

    Signs in once and serves the token to every Anthropic target, signing
    in again only when the token is close to expiry. A failure is kept
    too: every target reports it, and the probe does not hammer STS and
    the token endpoint once per target to learn the same thing.
    """

    def __init__(self) -> None:
        self._token: str | None = None
        self._expires_at = 0.0
        self._failure: tuple[str, str, str | None] | None = None

    def get(self) -> tuple[str | None, str | None, str | None, str | None]:
        """``(token, failure_status, failure_message, failure_kind)``."""
        if self._failure is not None:
            return (None, *self._failure)
        now = _monotonic()
        if self._token is None or now >= self._expires_at - FEDERATION_REFRESH_MARGIN_SECONDS:
            token, expires_in, status, message, kind = _exchange()
            if token is None:
                self._failure = (status, message, kind)
                return None, status, message, kind
            self._token = token
            self._expires_at = now + expires_in
        return self._token, None, None, None


# ---------- Message hygiene ---------------------------------------------

#: Anything shaped like a provider key. OpenAI echoes a masked prefix of
#: a rejected key in its 401 body ("Incorrect API key provided:
#: sk-proj-****abcd"), and a masked key is still not something to email.
#: The same shape also covers a federated access token (sk-ant-oat01-...).
_KEY_SHAPE = re.compile(r"sk-[A-Za-z0-9_\-*]{4,}")

#: A JWT: three base64url segments, the first a JSON header ("eyJ").
#: Token endpoints sometimes echo the assertion back in an error body,
#: and an AWS-signed identity token is a credential until it expires.
_JWT_SHAPE = re.compile(r"eyJ[A-Za-z0-9_\-]*\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")

_MESSAGE_LIMIT = 200


def _sanitize(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Make a provider message safe and short enough to email.

    Secrets are removed by exact value first and then by shape, so a key
    or token is redacted even when the provider mangles or partially
    masks it.
    """
    out = text or ""
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    out = _JWT_SHAPE.sub("[REDACTED]", out)
    out = _KEY_SHAPE.sub("[REDACTED]", out)
    out = " ".join(out.split())
    out = out.encode("ascii", "replace").decode("ascii")
    if len(out) > _MESSAGE_LIMIT:
        out = out[: _MESSAGE_LIMIT - 3] + "..."
    return out


# ---------- HTTP --------------------------------------------------------


def _build_request(
    provider: str, model_id: str, key: str, *, bearer: bool = False
) -> urllib.request.Request:
    """One minimal completion request.

    ``temperature`` is omitted for both providers: the API default is the
    one value every model accepts, including the Opus models that reject
    anything else and the default-only GPT-5.5 / GPT-6 models. Nothing
    else is sent either: no ``thinking`` (claude-opus-5-5 400s on any
    attempt to disable it) and never the server-side ``fallbacks``
    parameter, which would let a different model answer for this one.

    ``bearer`` sends an Anthropic credential as a federated access token
    instead of an API key.
    """
    messages = [{"role": "user", "content": PROBE_PROMPT}]
    if provider == "anthropic":
        url = ANTHROPIC_URL
        auth = {"Authorization": f"Bearer {key}"} if bearer else {"x-api-key": key}
        headers = {**auth, "anthropic-version": ANTHROPIC_VERSION}
        payload = {"model": model_id, "max_tokens": PROBE_MAX_TOKENS, "messages": messages}
    else:
        url = OPENAI_URL
        headers = {"Authorization": f"Bearer {key}"}
        token_kwarg = (
            "max_completion_tokens"
            if model_id.lower().startswith(_OPENAI_COMPLETION_TOKENS_PREFIXES)
            else "max_tokens"
        )
        payload = {"model": model_id, "messages": messages, token_kwarg: PROBE_MAX_TOKENS}
    headers["content-type"] = "application/json"
    return urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )


def _send(
    req: urllib.request.Request, *, read_body: bool = False
) -> tuple[int | None, dict | None, str, str | None]:
    """Send once. Returns ``(http_status, json_body, text, retry_after)``.

    ``http_status`` is None for a failure below HTTP (DNS, TLS, refused,
    timed out). Nothing raised here escapes: every outcome is data. A
    success's body is read only when asked for (the token exchange needs
    it; a probe completion does not).
    """
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
            text = resp.read().decode("utf-8", "replace") if read_body else ""
            return resp.status, None, text, None
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - a body we cannot read is just empty
            text = ""
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = None
        retry_after = e.headers.get("retry-after") if e.headers else None
        return e.code, body if isinstance(body, dict) else None, text, retry_after
    except Exception as e:  # noqa: BLE001 - URLError, timeout, reset: all network
        return None, None, f"{type(e).__name__}: {e}", None


def _error_fields(body: dict | None) -> tuple[str | None, str | None, str | None]:
    """``(type, code, message)`` from either provider's error envelope."""
    inner = (body or {}).get("error")
    if not isinstance(inner, dict):
        return None, None, None

    def _str(key: str) -> str | None:
        value = inner.get(key)
        return value if isinstance(value, str) else None

    return _str("type"), _str("code"), _str("message")


# ---------- Classification ---------------------------------------------


def classify(provider: str, http_status: int | None, body: dict | None, text: str) -> str:
    """Sort one response into a status.

    Billing is checked before the status code means anything, for the
    same reason the runners do it: Anthropic reports an empty balance as
    a plain 400 and OpenAI reports exhausted quota as a 429, statuses
    that otherwise mean "malformed" and "slow down".
    """
    if http_status is not None and 200 <= http_status < 300:
        return OK
    err_type, err_code, err_message = _error_fields(body)
    message = (err_message or text or "").lower()

    if provider == "anthropic":
        # Positive evidence only, as in _is_billing_error: a 402, the
        # documented billing_error type, or the credit sentence on a 400.
        if http_status == 402 or err_type == "billing_error":
            return BILLING
        if http_status == 400 and _ANTHROPIC_CREDIT_MARKER in message:
            return BILLING
    else:
        # Machine-readable code or type only; prose is not trusted.
        for value in (err_code, err_type):
            if value and value.lower() in _OPENAI_BILLING_CODES:
                return BILLING

    # Model before auth: OpenAI answers a project that has lost access to
    # a model with a 403 carrying model_not_found. The key is fine there,
    # and AUTH's action (replace the key) would be the wrong fix.
    if http_status == 404 or err_type == "not_found_error" or err_code == "model_not_found":
        return MODEL_GONE
    if http_status in (401, 403):
        return AUTH
    return INCONCLUSIVE


def _retryable(http_status: int | None) -> bool:
    return http_status is None or http_status == 429 or http_status >= 500


def _backoff(retry_after: str | None) -> float:
    try:
        wanted = float(retry_after) if retry_after is not None else DEFAULT_BACKOFF_SECONDS
    except ValueError:
        wanted = DEFAULT_BACKOFF_SECONDS
    return max(0.0, min(wanted, MAX_BACKOFF_SECONDS))


def probe_target(target: dict, key: str, *, bearer: bool = False) -> dict:
    """Probe one target. At most two requests: one, plus one retry when
    the first answer was a 429, a 5xx or a network failure that did not
    classify as billing."""
    provider, model_id = target["provider"], target["model_id"]
    attempts = 0
    while True:
        attempts += 1
        http_status, body, text, retry_after = _send(
            _build_request(provider, model_id, key, bearer=bearer)
        )
        status = classify(provider, http_status, body, text)
        if status == INCONCLUSIVE and _retryable(http_status) and attempts == 1:
            _sleep(_backoff(retry_after))
            continue
        break
    _, _, err_message = _error_fields(body)
    return {
        "status": status,
        "http_status": http_status,
        "message": "" if status == OK else _sanitize(err_message or text, (key,)),
        "attempts": attempts,
    }


# ---------- Schedule awareness -----------------------------------------


def _next_run_week(now: dt.datetime) -> tuple[str, int]:
    """The ISO week label Monday's run will use, and its week number.

    scripts/run-weekly.sh labels a run with the ISO week of the day
    before it starts, so the Monday after ``now`` samples the week
    containing the Sunday before it. Fired on schedule that is the
    probe's own week; fired by hand midweek it is still the right one.
    """
    days_to_monday = 7 - now.weekday()  # Monday is 0, so always 1..7
    sunday = (now + dt.timedelta(days=days_to_monday - 1)).date()
    year, week, _ = sunday.isocalendar()
    return f"{year}-W{week:02d}", week


def _retired(target: dict, week: str) -> bool:
    """True once the target's last_week is before the coming run's label.

    Mirrors the last_week half of RunnerSpec.runs_in_week in
    meridian/config.py. A retired model is off the roster on purpose, so
    probing it would only page about a model nobody intends to run.
    """
    last = target.get("last_week")
    return bool(last) and week > last


def _in_run(target: dict, week: str, week_number: int) -> bool:
    """Whether the target is due in the run labelled ``week``: cadence
    plus the first/last week bounds, as RunnerSpec.runs_in_week."""
    cadence = target.get("cadence", "every_week")
    if cadence == "even_weeks" and week_number % 2 != 0:
        return False
    if cadence == "odd_weeks" and week_number % 2 != 1:
        return False
    first = target.get("first_week")
    if first and week < first:
        return False
    return not _retired(target, week)


# ---------- Reporting --------------------------------------------------


_ACTIONS = {
    ("anthropic", BILLING): "Top up Anthropic credit before Monday 09:00 UTC. Auto-reload is off by design, so nothing else will.",
    ("openai", BILLING): "Add OpenAI credit or raise the project's usage limit before Monday 09:00 UTC.",
    AUTH: "The key was rejected or is missing. Put a working key in {param} with aws ssm put-parameter (see infra/terraform/ec2-cohabit/README.md) before Monday 09:00 UTC.",
    MODEL_GONE: "The provider no longer serves this model id. Update meridian/config.yaml and var.provider_probe_targets together, and note the series break on the methodology page.",
    INCONCLUSIVE: "Not a known failure shape. Re-run the probe by hand (scripts/ec2-runbook.md) and read /aws/lambda/meridian-provider-probe if it repeats.",
}

#: AUTH for Anthropic under federation. There is no key to replace: the
#: fix is in the federation rule, its service account and workspace, or
#: the AWS account's setting, and the Console records which one.
_FEDERATION_AUTH_ACTION = (
    "Anthropic did not accept the federated credential. Open federation "
    "rule {rule} in the Claude Console (Workload identity): its "
    "authentication history records why an exchange was refused, and its "
    "scope must cover Messages. If the message above says outbound web "
    "identity federation is off, turn it back on in IAM account settings. "
    "Fix before Monday 09:00 UTC: the instance authenticates the same way."
)

#: Credential failures that say something about this function or the
#: path to the provider, not about the credential. Nothing was sent to
#: the provider, so the generic INCONCLUSIVE advice (re-run, read the
#: logs) would point away from the actual fault.
_CREDENTIAL_ACTIONS = {
    # An SSM read that failed for a reason other than ParameterNotFound.
    CRED_SSM: (
        "The probe could not read {param}, so these models were not checked. "
        "Check the meridian-provider-probe role's ssm:GetParameter (and "
        "kms:Decrypt, if the parameter moved to a customer managed key) grant."
    ),
    CRED_STS: (
        "The probe could not get an AWS identity token, so these models were "
        "not checked. Check the meridian-provider-probe role's "
        "sts:GetWebIdentityToken grant and that outbound web identity "
        "federation is enabled in IAM account settings. If the message says "
        "boto3 has no GetWebIdentityToken, ship a newer boto3 in the zip."
    ),
    CRED_EXCHANGE: (
        "Anthropic's token endpoint did not complete the federated sign-in, "
        "so these models were not checked. Re-run the probe by hand "
        "(scripts/ec2-runbook.md) and read /aws/lambda/meridian-provider-probe "
        "if it repeats."
    ),
}


def _federated(provider: str) -> bool:
    return provider == "anthropic" and FEDERATION is not None


def _action(provider: str, status: str, hits: list[dict] = ()) -> str:
    kinds = {r.get("credential_failure") for r in hits}
    if status == INCONCLUSIVE and hits and len(kinds) == 1 and None not in kinds:
        text = _CREDENTIAL_ACTIONS[kinds.pop()]
    elif status == AUTH and _federated(provider):
        text = _FEDERATION_AUTH_ACTION
    else:
        text = _ACTIONS.get((provider, status)) or _ACTIONS.get(status, "")
    rule = FEDERATION["federation_rule_id"] if FEDERATION else ""
    return text.format(param=_key_param(provider), rule=rule)


def _short_model(model_id: str) -> str:
    """claude-haiku-4-5-20251001 -> haiku-4-5. Subject lines are short."""
    short = model_id[len("claude-"):] if model_id.startswith("claude-") else model_id
    return re.sub(r"-\d{8}$", "", short)


def _groups(results: list[dict]) -> list[tuple[str, str, list[dict]]]:
    """Non-OK results grouped by (provider, status), most severe first,
    providers in roster order within a status."""
    providers = list(dict.fromkeys(r["provider"] for r in results))
    out = []
    for status in STATUS_ORDER:
        for provider in providers:
            hits = [r for r in results if r["provider"] == provider and r["status"] == status]
            if hits:
                out.append((provider, status, hits))
    return out


def _subject(level: str, groups: list[tuple[str, str, list[dict]]]) -> str:
    parts = [
        f"{provider} {status} ({', '.join(_short_model(r['model_id']) for r in hits)})"
        for provider, status, hits in groups
    ]
    subject = f"{level} provider-probe " + "; ".join(parts)
    subject = subject.encode("ascii", "replace").decode("ascii")
    # SNS rejects a Subject over 100 characters, which would turn a
    # detected failure into an unreported one.
    if len(subject) > 100:
        subject = subject[:97] + "..."
    return subject


def _body(results: list[dict], week: str, groups) -> str:
    failed = sum(1 for r in results if r["status"] != OK)
    lines = [
        f"Provider probe ahead of Monday's run ({week}, starts 09:00 UTC).",
        f"{failed} of {len(results)} targets are not OK.",
        "",
    ]
    for r in results:
        code = r["http_status"] if r["http_status"] is not None else "no response"
        when = "in Monday's run" if r["in_next_run"] else "not in Monday's run"
        lines.append(
            f"  {r['status']:<12} {r['provider']}/{r['model_id']} "
            f"({r['role']}, {when}) HTTP {code}"
        )
        if r["message"]:
            lines.append(f"               {r['message']}")
    lines += ["", "What to do:"]
    for provider, status, hits in groups:
        models = ", ".join(r["model_id"] for r in hits)
        lines.append(f"  {provider} {status} ({models}):")
        lines.append(f"    {_action(provider, status, hits)}")
    lines += [
        "",
        "Credit is account-wide, so a billing failure on a model that is",
        "not in Monday's run still stops the ones that are. The stance",
        "classifier runs every week whichever frontier models do.",
        "",
        "Re-check after fixing: scripts/ec2-runbook.md, 'Provider probe'.",
    ]
    return "\n".join(lines) + "\n"


def _alert(subject: str, message: str) -> None:
    """Publish, and raise if it did not land.

    Same contract as the canary: a probe that found a problem and could
    not say so must surface as a function error, so that
    meridian-provider-probe-errors pages through CloudWatch's own path to
    the topic instead of through the grant that just failed.
    """
    try:
        sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject, Message=message)
    except Exception:
        _log.exception("provider probe could not publish to SNS; escalating via Errors")
        raise


def lambda_handler(event, context):  # noqa: ANN001, ARG001 - AWS signature
    now = dt.datetime.now(dt.timezone.utc)
    week, week_number = _next_run_week(now)

    keys: dict[str, tuple[str | None, str | None, str | None]] = {}
    # One per invocation, never module level: a warm container must not
    # serve last Sunday's token, or last Sunday's failure.
    bearer = _FederatedBearer() if FEDERATION is not None else None
    results = []
    retired = []
    for target in TARGETS:
        provider = target["provider"]
        if _retired(target, week):
            _log.info(
                "provider-probe: %s/%s retired after %s; not probed for %s",
                provider, target["model_id"], target["last_week"], week,
            )
            retired.append(f"{provider}/{target['model_id']}")
            continue
        federated = _federated(provider)
        if federated:
            key, key_status, key_message, failure_kind = bearer.get()
        else:
            if provider not in keys:
                keys[provider] = _read_key(provider)
            key, key_status, key_message = keys[provider]
            failure_kind = CRED_SSM if key_status == INCONCLUSIVE else None
        if key is None:
            outcome = {
                "status": key_status,
                "http_status": None,
                "message": key_message,
                "attempts": 0,
                "credential_failure": failure_kind,
            }
        else:
            outcome = probe_target(target, key, bearer=federated)
        result = {
            "provider": provider,
            "model_id": target["model_id"],
            "role": target.get("role", "runner"),
            "cadence": target.get("cadence", "every_week"),
            "in_next_run": _in_run(target, week, week_number),
            **outcome,
        }
        _log.info(
            "provider-probe: %s/%s %s http=%s attempts=%d %s",
            provider, result["model_id"], result["status"],
            result["http_status"], result["attempts"], result["message"],
        )
        results.append(result)

    groups = _groups(results)
    if not groups:
        _log.info("provider-probe: all %d targets OK for %s", len(results), week)
        return {
            "ok": True,
            "level": OK,
            "week": week,
            "published": False,
            "results": results,
            "retired": retired,
        }

    # A Sunday on which no target reached its provider (every key read
    # failed) has checked nothing, which is the gap this function exists
    # to close. That is a page even though no status alone would be.
    nothing_probed = all(r["attempts"] == 0 for r in results)
    page = nothing_probed or any(status in PAGE_STATUSES for _, status, _ in groups)
    level = "PAGE" if page else "WARN"
    subject = _subject(level, groups)
    _alert(subject, _body(results, week, groups))
    return {
        "ok": False,
        "level": level,
        "week": week,
        "published": True,
        "subject": subject,
        "results": results,
        "retired": retired,
    }
