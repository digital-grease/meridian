"""Anthropic credentials: Workload Identity Federation on AWS, an API key elsewhere.

On the EC2 runner, Anthropic is reached without a stored secret. The
instance role asks AWS STS for a signed identity token
(``GetWebIdentityToken``), and the Anthropic SDK exchanges that token at
``/v1/oauth/token`` for a short-lived access token bound to a service
account in the meridian workspace. The SDK refreshes the access token
before it expires and asks this module for a new identity token each
time. STS tokens carry a ``jti`` claim and can be exchanged only once, so
every exchange gets a freshly minted one rather than a cached file.

The federation settings are plain environment variables, the names the
SDK itself documents:

  ANTHROPIC_FEDERATION_RULE_ID    fdrl_...  (selects federation)
  ANTHROPIC_ORGANIZATION_ID       organization UUID (required with the rule)
  ANTHROPIC_SERVICE_ACCOUNT_ID    svac_...  (optional; the rule decides)
  ANTHROPIC_WORKSPACE_ID          wrkspc_.. (optional for a one-workspace rule)

None of them is a secret. On the instance they live in
``/etc/meridian/config.env``, outside the public repository.

Without ``ANTHROPIC_FEDERATION_RULE_ID`` this module returns ``None`` and
callers fall back to ``ANTHROPIC_API_KEY``, which is how a laptop runs.
With it, an API key or auth token in the environment is refused outright:
the SDK would let a key silently outrank federation, and a run that
quietly authenticated some other way than configured is exactly the kind
of ambiguity the run log cannot show afterwards.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable

from anthropic import WorkloadIdentityCredentials
from anthropic.lib.credentials import WorkloadIdentityError

_log = logging.getLogger(__name__)

RULE_VAR = "ANTHROPIC_FEDERATION_RULE_ID"
ORGANIZATION_VAR = "ANTHROPIC_ORGANIZATION_ID"
SERVICE_ACCOUNT_VAR = "ANTHROPIC_SERVICE_ACCOUNT_ID"
WORKSPACE_VAR = "ANTHROPIC_WORKSPACE_ID"

#: Credentials that would compete with federation. Either one being set
#: alongside a federation rule is a configuration error.
STATIC_CREDENTIAL_VARS: tuple[str, ...] = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

#: The audience Anthropic's federation rules match on.
AUDIENCE = "https://api.anthropic.com"

#: Lifetime asked of STS. The minted Anthropic token lives at most twice
#: the JWT's remaining lifetime, and at most the rule's own limit (600 s
#: from the Console wizard), so 900 s never shortens it.
JWT_LIFETIME_SECONDS = 900

#: GetWebIdentityToken exists only on regional STS endpoints.
DEFAULT_STS_REGION = "us-east-2"

#: STS error codes that will not clear up by asking again: the role lacks
#: the permission, or the account has outbound federation switched off.
#: Anything else (throttling, a network blip, a credentials refresh race
#: on the instance) is treated as transient.
TERMINAL_STS_CODES = frozenset({
    "AccessDenied",
    "AccessDeniedException",
    "OutboundWebIdentityFederationDisabledException",
    "InvalidClientTokenId",
    "UnrecognizedClientException",
    "InvalidParameterValue",
    "ValidationError",
})


class AnthropicAuthConfigError(RuntimeError):
    """The environment asks for federation but cannot support it."""


class IdentityTokenError(WorkloadIdentityError):
    """AWS STS could not supply an identity token.

    Subclasses the SDK's error so callers handle one family of federation
    failures. ``terminal`` says whether asking again can help: a missing
    permission or a disabled account setting cannot, a throttle or a
    timeout can.
    """

    def __init__(self, message: str, *, code: str | None, terminal: bool) -> None:
        super().__init__(message)
        self.code = code
        self.terminal = terminal


def federation_configured() -> bool:
    """Whether this process is set up to use Workload Identity Federation."""
    return bool(os.environ.get(RULE_VAR, "").strip())


def _sts_region() -> str:
    for var in ("MERIDIAN_STS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    return DEFAULT_STS_REGION


def sts_identity_token_provider(
    *,
    region: str | None = None,
    client_factory: Callable[[str], Any] | None = None,
) -> Callable[[], str]:
    """A zero-argument function returning a fresh AWS-signed JWT per call.

    ``client_factory`` exists for tests; production builds a boto3 STS
    client for ``region`` (default: the process's AWS region) on first
    use and keeps it.
    """
    state: dict[str, Any] = {}

    def _client() -> Any:
        if "client" not in state:
            name = region or _sts_region()
            if client_factory is not None:
                state["client"] = client_factory(name)
            else:
                import boto3  # noqa: PLC0415 - kept off the laptop's import path

                state["client"] = boto3.client("sts", region_name=name)
        return state["client"]

    def provide() -> str:
        try:
            client = _client()
            call = getattr(client, "get_web_identity_token", None)
            if call is None:
                raise IdentityTokenError(
                    "AWS STS GetWebIdentityToken is not available in this "
                    "boto3/botocore; upgrade them",
                    code="UnknownOperation",
                    terminal=True,
                )
            resp = call(
                Audience=[AUDIENCE],
                SigningAlgorithm="RS256",
                DurationSeconds=JWT_LIFETIME_SECONDS,
            )
        except IdentityTokenError:
            raise
        except Exception as e:  # noqa: BLE001 - classified here, never swallowed
            code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code")
            raise IdentityTokenError(
                f"AWS STS GetWebIdentityToken failed ({code or type(e).__name__})",
                code=code,
                terminal=code in TERMINAL_STS_CODES,
            ) from e
        token = (resp or {}).get("WebIdentityToken")
        if not isinstance(token, str) or not token:
            raise IdentityTokenError(
                "AWS STS GetWebIdentityToken returned no token",
                code=None,
                terminal=False,
            )
        return token

    return provide


def anthropic_credentials(
    *,
    identity_token_provider: Callable[[], str] | None = None,
    http_client: Any = None,
) -> WorkloadIdentityCredentials | None:
    """Federated credentials if configured, else ``None`` (use an API key).

    Raises :class:`AnthropicAuthConfigError` when federation is selected
    but the organization is missing, or when a static credential is set
    alongside it. ``identity_token_provider`` and ``http_client`` are for
    tests.
    """
    if not federation_configured():
        return None

    organization_id = os.environ.get(ORGANIZATION_VAR, "").strip()
    if not organization_id:
        raise AnthropicAuthConfigError(
            f"{RULE_VAR} is set but {ORGANIZATION_VAR} is not; both are needed "
            "for Workload Identity Federation"
        )
    competing = [v for v in STATIC_CREDENTIAL_VARS if os.environ.get(v)]
    if competing:
        raise AnthropicAuthConfigError(
            f"{RULE_VAR} selects Workload Identity Federation, but "
            f"{', '.join(competing)} is also set. Unset it: the SDK would let it "
            "outrank federation without saying so."
        )

    kwargs: dict[str, Any] = {
        "identity_token_provider": identity_token_provider or sts_identity_token_provider(),
        "federation_rule_id": os.environ[RULE_VAR].strip(),
        "organization_id": organization_id,
        "service_account_id": os.environ.get(SERVICE_ACCOUNT_VAR, "").strip() or None,
        "workspace_id": os.environ.get(WORKSPACE_VAR, "").strip() or None,
    }
    if http_client is not None:
        kwargs["http_client"] = http_client
    _log.info(
        "anthropic: using Workload Identity Federation (rule %s, workspace %s)",
        kwargs["federation_rule_id"],
        kwargs["workspace_id"] or "rule default",
    )
    return WorkloadIdentityCredentials(**kwargs)


def anthropic_client_auth() -> dict[str, Any]:
    """Keyword arguments for :class:`~meridian.runners.anthropic.AnthropicRunner`.

    ``{"credentials": ...}`` under federation, otherwise
    ``{"api_key": $ANTHROPIC_API_KEY}`` (possibly ``None``, which leaves
    the SDK to its own lookup, as before federation existed).
    """
    credentials = anthropic_credentials()
    if credentials is not None:
        return {"credentials": credentials}
    return {"api_key": os.environ.get("ANTHROPIC_API_KEY")}


def is_terminal_federation_error(e: WorkloadIdentityError) -> bool:
    """Whether a federation failure will persist if the call is repeated.

    An STS failure carries its own verdict. An exchange the token endpoint
    rejected (400, 401, 403) is a rule or configuration problem; an
    unreachable endpoint or a 5xx is not.
    """
    if isinstance(e, IdentityTokenError):
        return e.terminal
    return getattr(e, "status_code", None) in (400, 401, 403)
