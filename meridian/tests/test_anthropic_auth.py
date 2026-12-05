"""Workload Identity Federation for the Anthropic runners.

Covers credential selection from the environment, the STS identity-token
provider, and the runner end to end: a real ``AsyncAnthropic`` client
whose token exchange and Messages calls are served by mock transports, so
the SDK's own exchange and refresh code runs, and only the network is
fake.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from anthropic import AsyncAnthropic, WorkloadIdentityCredentials
from anthropic.lib.credentials import WorkloadIdentityError

from meridian import anthropic_auth, secrets
from meridian.anthropic_auth import (
    AUDIENCE,
    AnthropicAuthConfigError,
    IdentityTokenError,
    anthropic_client_auth,
    anthropic_credentials,
    is_terminal_federation_error,
    sts_identity_token_provider,
)
from meridian.runners.anthropic import AnthropicRunner, _map_error
from meridian.runners.base import AuthError, UpstreamError

RULE = "fdrl_test"
ORG = "00000000-0000-0000-0000-000000000001"
SA = "svac_test"
WS = "wrkspc_test"
ACCESS_TOKEN = "sk-ant-oat01-test-access-token"

_ENV = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "MERIDIAN_STS_REGION",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "MERIDIAN_SECRETS_SSM",
    "MERIDIAN_SECRETS_SSM_ANTHROPIC_PATH",
    "MERIDIAN_SECRETS_SSM_OPENAI_PATH",
    "OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)


def _federate(monkeypatch, *, service_account=True, workspace=True):
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", RULE)
    monkeypatch.setenv("ANTHROPIC_ORGANIZATION_ID", ORG)
    if service_account:
        monkeypatch.setenv("ANTHROPIC_SERVICE_ACCOUNT_ID", SA)
    if workspace:
        monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", WS)


# ---------- Selection -----------------------------------------------------


def test_no_federation_means_api_key_path(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-laptop")
    assert anthropic_credentials() is None
    assert anthropic_client_auth() == {"api_key": "sk-ant-laptop"}


def test_no_federation_and_no_key_leaves_sdk_lookup_alone():
    assert anthropic_client_auth() == {"api_key": None}


def test_federation_returns_credentials(monkeypatch):
    _federate(monkeypatch)
    creds = anthropic_credentials(identity_token_provider=lambda: "jwt")
    assert isinstance(creds, WorkloadIdentityCredentials)
    assert set(anthropic_client_auth()) == {"credentials"}


def test_federation_without_organization_is_refused(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", RULE)
    with pytest.raises(AnthropicAuthConfigError, match="ANTHROPIC_ORGANIZATION_ID"):
        anthropic_credentials()


@pytest.mark.parametrize("var", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_federation_next_to_a_static_credential_is_refused(monkeypatch, var):
    _federate(monkeypatch)
    monkeypatch.setenv(var, "sk-ant-leftover")
    with pytest.raises(AnthropicAuthConfigError, match=var):
        anthropic_credentials()


def test_blank_rule_is_not_federation(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "  ")
    assert anthropic_credentials() is None


def test_runner_refuses_key_and_credentials_together(monkeypatch):
    _federate(monkeypatch)
    creds = anthropic_credentials(identity_token_provider=lambda: "jwt")
    with pytest.raises(ValueError, match="not both"):
        AnthropicRunner("claude-opus-5-5", api_key="sk-ant-x", credentials=creds)


def test_runner_constructs_with_credentials(monkeypatch):
    _federate(monkeypatch)
    creds = anthropic_credentials(identity_token_provider=lambda: "jwt")
    r = AnthropicRunner("claude-opus-5-5", credentials=creds)
    assert r.client is not None


# ---------- STS identity tokens -------------------------------------------


class FakeSTS:
    def __init__(self, *, tokens=None, error=None):
        self.calls: list[dict] = []
        self._tokens = list(tokens or ["jwt-1", "jwt-2", "jwt-3"])
        self._error = error

    def get_web_identity_token(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return {"WebIdentityToken": self._tokens.pop(0)}


class ClientError(Exception):
    """Shaped like botocore's: the code is in ``response``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "nope"}}


def test_sts_provider_asks_for_the_anthropic_audience_every_time():
    sts = FakeSTS()
    regions: list[str] = []

    def factory(region):
        regions.append(region)
        return sts

    provide = sts_identity_token_provider(region="us-east-2", client_factory=factory)
    assert provide() == "jwt-1"
    assert provide() == "jwt-2"
    # One client, a fresh token per call: STS tokens are single-use.
    assert regions == ["us-east-2"]
    assert len(sts.calls) == 2
    assert sts.calls[0] == {
        "Audience": [AUDIENCE],
        "SigningAlgorithm": "RS256",
        "DurationSeconds": 900,
    }


def test_sts_region_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    regions: list[str] = []
    provide = sts_identity_token_provider(
        client_factory=lambda r: regions.append(r) or FakeSTS()
    )
    provide()
    assert regions == ["us-west-2"]


def test_sts_region_override_wins(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("MERIDIAN_STS_REGION", "eu-west-1")
    regions: list[str] = []
    sts_identity_token_provider(client_factory=lambda r: regions.append(r) or FakeSTS())()
    assert regions == ["eu-west-1"]


@pytest.mark.parametrize(
    "code,terminal",
    [
        ("AccessDenied", True),
        ("OutboundWebIdentityFederationDisabledException", True),
        ("Throttling", False),
        ("ServiceUnavailable", False),
    ],
)
def test_sts_failures_are_classified(code, terminal):
    provide = sts_identity_token_provider(
        client_factory=lambda r: FakeSTS(error=ClientError(code))
    )
    with pytest.raises(IdentityTokenError) as info:
        provide()
    assert info.value.code == code
    assert info.value.terminal is terminal
    assert isinstance(info.value, WorkloadIdentityError)


def test_sts_network_failure_is_transient():
    provide = sts_identity_token_provider(
        client_factory=lambda r: FakeSTS(error=ConnectionError("timed out"))
    )
    with pytest.raises(IdentityTokenError) as info:
        provide()
    assert info.value.terminal is False


def test_botocore_without_the_operation_is_terminal():
    class OldSTS:
        pass

    provide = sts_identity_token_provider(client_factory=lambda r: OldSTS())
    with pytest.raises(IdentityTokenError, match="not available") as info:
        provide()
    assert info.value.terminal is True


def test_empty_token_is_transient():
    provide = sts_identity_token_provider(client_factory=lambda r: FakeSTS(tokens=[""]))
    with pytest.raises(IdentityTokenError, match="no token") as info:
        provide()
    assert info.value.terminal is False


def test_installed_boto3_has_the_operation():
    """The pinned boto3 must know GetWebIdentityToken, or the instance
    fails on its first exchange."""
    import boto3

    client = boto3.client("sts", region_name="us-east-2")
    assert hasattr(client, "get_web_identity_token")


# ---------- Error mapping ---------------------------------------------------


@pytest.mark.parametrize(
    "error,expected",
    [
        (IdentityTokenError("x", code="AccessDenied", terminal=True), AuthError),
        (IdentityTokenError("x", code="Throttling", terminal=False), UpstreamError),
        (WorkloadIdentityError("rejected", status_code=401), AuthError),
        (WorkloadIdentityError("bad request", status_code=400), AuthError),
        (WorkloadIdentityError("forbidden", status_code=403), AuthError),
        (WorkloadIdentityError("down", status_code=503), UpstreamError),
        (WorkloadIdentityError("Failed to reach token endpoint"), UpstreamError),
    ],
)
def test_federation_errors_map_to_runner_errors(error, expected):
    assert is_terminal_federation_error(error) is (expected is AuthError)
    mapped = _map_error(error)
    assert type(mapped) is expected
    assert "federated sign-in failed" in str(mapped)


# ---------- End to end through the SDK ------------------------------------


class Recorder:
    """Mock transports for the token endpoint and the Messages API."""

    def __init__(self, *, exchange_status=200, assertions=None):
        self.exchanges: list[dict] = []
        self.messages: list[httpx.Request] = []
        self.exchange_status = exchange_status
        self._assertions = list(assertions or ["jwt-a", "jwt-b", "jwt-c"])

    def identity_token(self) -> str:
        return self._assertions.pop(0)

    def token_endpoint(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/oauth/token"
        self.exchanges.append(json.loads(request.content))
        if self.exchange_status != 200:
            return httpx.Response(
                self.exchange_status,
                json={"type": "error", "error": {"type": "authentication_error",
                                                 "message": "Authentication failed"}},
            )
        return httpx.Response(
            200,
            json={"access_token": ACCESS_TOKEN, "token_type": "Bearer",
                  "expires_in": 600, "scope": "workspace:developer"},
        )

    async def messages_endpoint(self, request: httpx.Request) -> httpx.Response:
        self.messages.append(request)
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "pong"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        )


def _runner(monkeypatch, recorder: Recorder, *, provider=None) -> AnthropicRunner:
    _federate(monkeypatch)
    creds = anthropic_credentials(
        identity_token_provider=provider or recorder.identity_token,
        http_client=httpx.Client(transport=httpx.MockTransport(recorder.token_endpoint)),
    )
    client = AsyncAnthropic(
        credentials=creds,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(recorder.messages_endpoint)
        ),
        max_retries=0,
    )
    return AnthropicRunner("claude-opus-5-5", client=client)


def test_prepare_exchanges_then_sends_a_bearer_token(monkeypatch):
    rec = Recorder()
    asyncio.run(_runner(monkeypatch, rec).prepare())

    assert len(rec.exchanges) == 1
    body = rec.exchanges[0]
    assert body["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert body["assertion"] == "jwt-a"
    assert body["federation_rule_id"] == RULE
    assert body["organization_id"] == ORG
    assert body["service_account_id"] == SA
    assert body["workspace_id"] == WS

    assert len(rec.messages) == 1
    headers = rec.messages[0].headers
    assert headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert "x-api-key" not in headers


def test_sample_reuses_the_cached_access_token(monkeypatch):
    rec = Recorder()
    runner = _runner(monkeypatch, rec)

    async def go():
        await runner.prepare()
        return await runner.sample(
            "ping", prompt_id="p1", request_index=0, temperature=1.0, max_tokens=16
        )

    sample = asyncio.run(go())
    assert sample.text == "pong"
    assert len(rec.messages) == 2
    assert len(rec.exchanges) == 1


def test_rejected_exchange_halts_the_runner(monkeypatch):
    rec = Recorder(exchange_status=401)
    with pytest.raises(AuthError, match="federated sign-in failed"):
        asyncio.run(_runner(monkeypatch, rec).prepare())
    assert rec.messages == []


def test_sts_refusal_halts_the_runner(monkeypatch):
    rec = Recorder()

    def denied() -> str:
        raise IdentityTokenError("AccessDenied", code="AccessDenied", terminal=True)

    with pytest.raises(AuthError):
        asyncio.run(_runner(monkeypatch, rec, provider=denied).prepare())
    assert rec.exchanges == []
    assert rec.messages == []


def test_transient_sts_failure_does_not_halt_prepare(monkeypatch):
    """An inconclusive preflight samples anyway, as for any other blip."""
    rec = Recorder()

    def throttled() -> str:
        raise IdentityTokenError("Throttling", code="Throttling", terminal=False)

    asyncio.run(_runner(monkeypatch, rec, provider=throttled).prepare())
    assert rec.messages == []


# ---------- SSM resolution under federation -----------------------------------


def test_ssm_skips_the_anthropic_key_under_federation(monkeypatch):
    _federate(monkeypatch)
    monkeypatch.setenv("MERIDIAN_SECRETS_SSM", "1")
    monkeypatch.setenv("MERIDIAN_SECRETS_SSM_ANTHROPIC_PATH", "/meridian/anthropic")
    monkeypatch.setenv("MERIDIAN_SECRETS_SSM_OPENAI_PATH", "/meridian/openai")
    asked: list[str] = []

    class FakeSSM:
        def get_parameter(self, *, Name, WithDecryption):
            asked.append(Name)
            return {"Parameter": {"Value": "sk-openai-from-ssm"}}

    with patch("boto3.client", return_value=FakeSSM()):
        secrets.resolve_ssm_secrets()

    import os

    assert asked == ["/meridian/openai"]
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert os.environ["OPENAI_API_KEY"] == "sk-openai-from-ssm"
    # And the result is a runnable federation config, not a refused one.
    assert anthropic_auth.anthropic_credentials(identity_token_provider=lambda: "j")


def test_ssm_still_fetches_the_anthropic_key_without_federation(monkeypatch):
    monkeypatch.setenv("MERIDIAN_SECRETS_SSM", "1")
    monkeypatch.setenv("MERIDIAN_SECRETS_SSM_ANTHROPIC_PATH", "/meridian/anthropic")

    class FakeSSM:
        def get_parameter(self, *, Name, WithDecryption):
            return {"Parameter": {"Value": "sk-ant-from-ssm"}}

    with patch("boto3.client", return_value=FakeSSM()):
        secrets.resolve_ssm_secrets()

    import os

    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-from-ssm"
