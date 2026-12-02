"""Weekly-pipeline orchestrator Lambda: dispatch, deferral, and — the
reason this file exists — that no failure path exits silently.

2026-W30 and 2026-W31 were both lost to an uncaught
InsufficientInstanceCapacity from StartInstances. No SNS alert fired,
so the gap went unnoticed for two weeks. The alert assertions below
are regression tests for that, not incidental checks.

The Lambda lives outside the package (it ships as a zip built by
Terraform), so it is loaded by path rather than imported.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

LAMBDA_SRC = (
    Path(__file__).resolve().parents[2]
    / "infra/terraform/ec2-cohabit/lambda/orchestrator.py"
)

INSTANCE_ID = "i-0testtesttesttest"
ARCHIVE_BUCKET = "meridian-archive-test"

def _run_log_field_names() -> tuple[set[str], set[str]]:
    """(all fields, fields with no default) of RunLogEntry.

    The Lambda ships as a standalone zip and cannot import the package,
    so it builds the record by hand. The test can import, and does, so
    the two definitions are checked against each other rather than
    against a copied-out list that would rot. This matters because
    read_run_log() does `RunLogEntry(**obj)`: an extra key raises
    TypeError, a missing non-default key raises TypeError, and the
    record it would choke on is one retention policy keeps forever.
    """
    from dataclasses import MISSING, fields

    from meridian.pipeline.run_log import RunLogEntry

    all_names = {f.name for f in fields(RunLogEntry)}
    required = {
        f.name
        for f in fields(RunLogEntry)
        if f.default is MISSING and f.default_factory is MISSING
    }
    return all_names, required


class _FakeClock:
    """Stands in for the `time` module inside the orchestrator.

    Substituted for the module's own `time` reference rather than
    patching the real module, so nothing global is disturbed. sleep()
    advances the clock, which is what lets the retry-budget tests
    terminate instead of spinning.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Context:
    """Minimal stand-in for the Lambda context object."""

    def __init__(self, remaining_seconds: float = 900.0) -> None:
        self._remaining = remaining_seconds

    def get_remaining_time_in_millis(self) -> float:
        return self._remaining * 1000.0


def _client_error(code: str, op: str = "StartInstances") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def _started(previous: str = "stopped", current: str = "pending") -> dict:
    return {
        "StartingInstances": [
            {"PreviousState": {"Name": previous}, "CurrentState": {"Name": current}}
        ]
    }


def _status_ok() -> dict:
    return {
        "InstanceStatuses": [
            {
                "InstanceState": {"Name": "running"},
                "InstanceStatus": {"Status": "ok"},
                "SystemStatus": {"Status": "ok"},
            }
        ]
    }


def _load_orchestrator(monkeypatch, env: dict[str, str] | None = None):
    """Import the Lambda by path with stubbed AWS clients and a fake clock.

    Env goes in BEFORE exec_module on purpose: the module reads its
    configuration at import time into module-level constants, so anything
    a test wants to say about env parsing has to be said here. Setting the
    module attribute afterwards tests the attribute, not the parsing.
    """
    monkeypatch.setenv("INSTANCE_ID", INSTANCE_ID)
    monkeypatch.setenv("WRAPPER_SCRIPT_PATH", "/opt/meridian/run-weekly.sh")
    monkeypatch.setenv(
        "SNS_TOPIC_ARN", "arn:aws:sns:us-east-2:000000000000:meridian-pipeline-alerts"
    )
    monkeypatch.setenv("ARCHIVE_BUCKET", ARCHIVE_BUCKET)
    monkeypatch.setenv("ARCHIVE_BUCKET_PREFIX", "meridian/")
    # Not set by default, so the "unset falls back to 600" case is a real
    # observation rather than an accident of the developer's shell.
    monkeypatch.delenv("SSM_COMMAND_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("SSM_EXECUTION_TIMEOUT_SECONDS", raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)

    clients = {"ec2": MagicMock(name="ec2"), "ssm": MagicMock(name="ssm"),
               "sns": MagicMock(name="sns"), "s3": MagicMock(name="s3")}
    monkeypatch.setattr(boto3, "client", lambda name, *a, **k: clients[name])

    spec = importlib.util.spec_from_file_location("_lambda_orchestrator", LAMBDA_SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setattr(module, "time", _FakeClock())

    # Sensible defaults; individual tests override what they care about.
    clients["ec2"].start_instances.return_value = _started()
    clients["ec2"].describe_instance_status.return_value = _status_ok()
    clients["ssm"].send_command.return_value = {"Command": {"CommandId": "cmd-1"}}

    module.ec2, module.ssm, module.sns, module.s3 = (
        clients["ec2"], clients["ssm"], clients["sns"], clients["s3"]
    )
    return module


@pytest.fixture
def orch(monkeypatch):
    """Load a fresh orchestrator module with stubbed AWS clients."""
    return _load_orchestrator(monkeypatch)


@pytest.fixture
def load_orchestrator(monkeypatch):
    """Same, but the test chooses the environment the module imports with."""
    def _load(**env: str):
        return _load_orchestrator(monkeypatch, env)

    return _load


def _alert_subjects(module) -> list[str]:
    return [c.kwargs["Subject"] for c in module.sns.publish.call_args_list]


# ---------- happy path ----------------------------------------------


def test_dispatches_wrapper_when_instance_was_stopped(orch):
    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "dispatched"
    assert result["we_own_lifecycle"] is True
    assert result["ssm_command_id"] == "cmd-1"
    orch.ssm.send_command.assert_called_once()


def test_defers_without_dispatching_when_instance_already_running(orch):
    orch.ec2.start_instances.return_value = _started(previous="running",
                                                     current="running")

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "deferred"
    orch.ssm.send_command.assert_not_called()
    assert any("deferred" in s for s in _alert_subjects(orch))


def test_alert_subjects_are_printable_ascii(orch):
    """SNS documents Subject as printable ASCII, rejects anything else
    with an InvalidParameter ClientError, and _alert swallows a rejected
    publish, so a subject carrying an em-dash is an alert that silently
    never arrives and never complains. The deferral notice exercised here
    had exactly that, and it is the most frequently taken alert path in
    the function."""
    orch.ec2.start_instances.return_value = _started(previous="running",
                                                     current="running")

    orch.lambda_handler({"source": "scheduler"}, _Context())

    subjects = _alert_subjects(orch)
    assert subjects
    for subject in subjects:
        assert subject.isascii(), f"SNS will reject this subject: {subject!r}"
        assert subject.isprintable(), f"non-printable in subject: {subject!r}"


# ---------- capacity handling ---------------------------------------


def test_retries_capacity_error_then_succeeds(orch):
    orch.ec2.start_instances.side_effect = [
        _client_error("InsufficientInstanceCapacity"),
        _client_error("InsufficientInstanceCapacity"),
        _started(),
    ]

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "dispatched"
    assert orch.ec2.start_instances.call_count == 3
    orch.ssm.send_command.assert_called_once()


def test_capacity_exhaustion_alerts_and_raises(orch):
    """The 2026-W30/W31 regression: this must never fail quietly."""
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    subjects = _alert_subjects(orch)
    assert len(subjects) == 1
    assert "capacity unavailable" in subjects[0]
    orch.ssm.send_command.assert_not_called()


def test_capacity_retry_stays_within_its_budget(orch):
    """Start retries must not eat the readiness wait's reserved time."""
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )
    started = orch.time.monotonic()

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    elapsed = orch.time.monotonic() - started
    assert elapsed <= orch.START_RETRY_MAX_SECONDS


def test_capacity_retry_spends_almost_all_of_its_budget(orch):
    """The lower bound the upper-bound test structurally cannot catch.

    The old loop compared the NEXT backoff against the remaining budget
    and gave up when the backoff was larger, so it stopped early by
    construction: the 2026-08-10 trace retried at 15/30/60s and declared
    the budget exhausted at 145s of 240s, leaving ~95s of a capacity
    outage unwaited. Every assertion in place at the time passed. A
    ceiling test can never see under-use; only a floor can.
    """
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )
    started = orch.time.monotonic()

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    elapsed = orch.time.monotonic() - started
    assert elapsed >= 0.9 * orch.START_RETRY_MAX_SECONDS, (
        f"only spent {elapsed:.0f}s of a {orch.START_RETRY_MAX_SECONDS}s "
        "capacity-retry budget"
    )


def test_capacity_backoff_is_clamped_not_abandoned(orch):
    """No sleep may overrun the budget, and the last one must fill it.

    Clamping is what makes START_RETRY_MAX_BACKOFF reachable at all: at
    240s of budget the doubling sequence 15/30/60/120 needs ~265s before
    the 120 is ever selected, so under the old compare-and-abort rule it
    was dead code.
    """
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )
    sleeps: list[float] = []
    real_sleep = orch.time.sleep

    def _record(seconds: float) -> None:
        sleeps.append(seconds)
        real_sleep(seconds)

    orch.time.sleep = _record

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    assert sleeps, "capacity errors must be retried at least once"
    assert sum(sleeps) <= orch.START_RETRY_MAX_SECONDS
    # Doubling until the clamp bites, and no sleep beyond the cap.
    assert sleeps[0] == orch.START_RETRY_INITIAL_BACKOFF
    assert max(sleeps) <= orch.START_RETRY_MAX_BACKOFF
    # The tail is short because it was clamped to what was left, not
    # skipped because it did not fit.
    assert sleeps[-1] < orch.START_RETRY_MAX_BACKOFF


def test_recovery_after_capacity_retry_is_announced(orch):
    """A retry that works must say so.

    On 2026-08-10 the operator got "capacity unavailable, instance did
    not start" at 09:03 and nothing at all when the retry started the
    instance at 09:06:28, so the week looked lost for as long as it took
    someone to check the artifacts by hand.
    """
    orch.ec2.start_instances.side_effect = [
        _client_error("InsufficientInstanceCapacity"),
        _started(),
    ]

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "dispatched"
    assert any("recovered on retry" in s for s in _alert_subjects(orch))


def test_capacity_alert_does_not_declare_the_week_lost(orch):
    """The handler cannot know whether an async retry follows, so it is
    not allowed to tell the operator to disclose a data gap. That call
    belongs to the on_failure destination in lambda.tf, which fires only
    once the retries are spent."""
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    call = orch.sns.publish.call_args_list[0]
    assert "retry pending" in call.kwargs["Subject"]
    body = json.loads(call.kwargs["Message"])
    assert body["severity"] == "warning"
    assert "Do NOT record a data gap" in body["reason"]


# ---------- a lost week records itself -------------------------------


def _put_object_calls(module) -> list:
    return module.s3.put_object.call_args_list


def _failure_record(module) -> dict:
    calls = _put_object_calls(module)
    assert len(calls) == 1, f"expected exactly one failure record, got {len(calls)}"
    return json.loads(calls[0].kwargs["Body"].decode("utf-8"))


def test_capacity_failure_writes_a_run_log_record(orch):
    """2026-W30 and 2026-W31 left no line in the append-only run log, so
    the outage is prose on the methodology page and nothing else. A week
    that dies before the pipeline starts has to record itself."""
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    call = _put_object_calls(orch)[0]
    assert call.kwargs["Bucket"] == ARCHIVE_BUCKET
    week = orch._target_week_id()
    assert call.kwargs["Key"] == f"meridian/run_log/failures/{week}.json"

    entry = _failure_record(orch)
    assert entry["week_id"] == week
    assert entry["pairs_complete"] == 0
    assert entry["total_samples_written"] == 0
    assert "InsufficientInstanceCapacity" in entry["note"]
    assert entry["errors"][0]["error_type"] == "CapacityUnavailable"


def test_failure_record_matches_the_run_log_entry_shape(orch):
    """The record must survive read_run_log(), which does
    `RunLogEntry(**obj)` and raises on any unexpected key."""
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    entry = _failure_record(orch)
    all_fields, required = _run_log_field_names()
    assert set(entry) <= all_fields, (
        f"unknown key(s) {sorted(set(entry) - all_fields)} would make "
        "read_run_log() raise TypeError"
    )
    assert required <= set(entry), (
        f"missing required field(s) {sorted(required - set(entry))}"
    )

    from meridian.pipeline.run_log import RunLogEntry

    RunLogEntry(**entry)  # the actual reader path, not a proxy for it


def test_failure_record_targets_the_week_the_run_would_have_sampled(orch):
    """The Monday run samples the week that just ended, so a failure on
    Monday 2026-08-17 has to be filed against 2026-W33, not W34. Same
    rule as meridian.sampling.weeks.sampling_week_for."""
    from datetime import datetime, timezone

    monday = datetime(2026, 8, 17, 9, 3, tzinfo=timezone.utc)
    assert orch._target_week_id(monday) == "2026-W33"
    # And a Monday that lands in the first days of January still names
    # the outgoing ISO year.
    assert orch._target_week_id(
        datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
    ) == "2026-W01"


def test_unexpected_failure_also_records_the_week(orch):
    orch.ec2.start_instances.side_effect = _client_error("UnauthorizedOperation")

    with pytest.raises(ClientError):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    entry = _failure_record(orch)
    assert entry["pairs_complete"] == 0
    assert "ClientError" in entry["note"]


def test_ready_timeout_records_the_week(orch):
    """This path returns instead of raising, so no async retry and no
    on_failure destination follows it. Nothing else will file the record."""
    orch.ec2.describe_instance_status.return_value = {"InstanceStatuses": []}

    orch.lambda_handler({"source": "scheduler"}, _Context())

    entry = _failure_record(orch)
    assert "InstanceStatusOk" in entry["note"]


def test_run_log_record_is_skipped_when_no_bucket_is_configured(orch, monkeypatch):
    """A half-configured deployment must still fail loudly on SNS rather
    than blow up inside the bookkeeping that describes the failure."""
    monkeypatch.setattr(orch, "ARCHIVE_BUCKET", "")
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    orch.s3.put_object.assert_not_called()
    assert any("capacity unavailable" in s for s in _alert_subjects(orch))


def test_s3_failure_does_not_mask_the_original_error(orch):
    """Bookkeeping is never allowed to become the reported fault."""
    orch.s3.put_object.side_effect = _client_error("AccessDenied", "PutObject")
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    assert any("capacity unavailable" in s for s in _alert_subjects(orch))


def test_non_clienterror_from_s3_still_alerts(orch):
    """The regression the AccessDenied test above structurally cannot see.

    _record_failed_run guarded only ClientError, and it runs BEFORE
    _alert on every terminal path, so any other botocore exception took
    the alert with it: EndpointConnectionError, ConnectTimeoutError,
    ReadTimeoutError, NoCredentialsError and ParamValidationError are
    none of them ClientError. A capacity exhaustion with S3 unreachable
    published zero SNS messages, which is the 2026-W30/W31 silence
    reintroduced by the bookkeeping written to prevent it.

    The original fault must still be what propagates, and the alert must
    still go out.
    """
    orch.s3.put_object.side_effect = EndpointConnectionError(
        endpoint_url="https://s3.us-east-2.amazonaws.com"
    )
    orch.ec2.start_instances.side_effect = _client_error(
        "InsufficientInstanceCapacity"
    )

    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    assert orch.sns.publish.called, "an unreachable S3 swallowed the alert"
    assert any("capacity unavailable" in s for s in _alert_subjects(orch))


def test_non_clienterror_from_s3_still_stops_the_instance(orch):
    """Worse on the readiness-timeout path: it stops the instance itself
    rather than raising, so an escaping bookkeeping error skipped both the
    alert and the stop, leaving a g5.2xlarge running at roughly $1/hour
    with nothing said."""
    orch.s3.put_object.side_effect = EndpointConnectionError(
        endpoint_url="https://s3.us-east-2.amazonaws.com"
    )
    orch.ec2.describe_instance_status.return_value = {"InstanceStatuses": []}

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "ready_timeout"
    assert any("failed to become ready" in s for s in _alert_subjects(orch))
    orch.ec2.stop_instances.assert_called_once()


# ---------- SSM delivery deadline -----------------------------------


def test_ssm_command_timeout_is_read_from_the_environment(load_orchestrator):
    """The env var was set by Terraform and read by nobody until 2026-08:
    _send_wrapper hardcoded 600, so raising the variable applied cleanly
    and changed nothing.

    The environment has to be set before the module is imported for this
    to mean anything. An earlier version of this test never touched the
    environment at all: it asserted 600 with the variable unset, which the
    old hardcoded 600 also satisfied, and then assigned the module
    attribute directly, which proves only that _send_wrapper reads a
    module global. Both halves passed against the code they existed to
    reject.
    """
    module = load_orchestrator(SSM_COMMAND_TIMEOUT_SECONDS="1234")

    assert module.SSM_COMMAND_TIMEOUT_SECONDS == 1234
    module.lambda_handler({"source": "scheduler"}, _Context())
    assert module.ssm.send_command.call_args.kwargs["TimeoutSeconds"] == 1234


def test_ssm_command_timeout_defaults_when_unset(load_orchestrator):
    """No variable at all keeps the value the call was hardcoded to, so
    wiring the knob up changed nothing on its own."""
    module = load_orchestrator()

    assert module.SSM_COMMAND_TIMEOUT_SECONDS == 600
    module.lambda_handler({"source": "scheduler"}, _Context())
    assert module.ssm.send_command.call_args.kwargs["TimeoutSeconds"] == 600


def test_ssm_command_timeout_falls_back_when_the_variable_is_empty(load_orchestrator):
    """Terraform renders this with tostring(var.ssm_command_timeout_seconds),
    and an unset or blanked tfvar renders an empty string rather than
    removing the variable. int("") raises ValueError at import, which in a
    Lambda is an init failure with no handler code running to explain it,
    so the `or "600"` in the parse is load-bearing."""
    module = load_orchestrator(SSM_COMMAND_TIMEOUT_SECONDS="")

    assert module.SSM_COMMAND_TIMEOUT_SECONDS == 600
    module.lambda_handler({"source": "scheduler"}, _Context())
    assert module.ssm.send_command.call_args.kwargs["TimeoutSeconds"] == 600


# ---------- the execution ceiling, which is a different knob ----------
#
# TimeoutSeconds above bounds DELIVERY. These bound the RUN. The module
# shipped believing the second thing did not exist on this side, so
# AWS-RunShellScript's `executionTimeout` default of 3600 s applied
# unannounced and SIGKILLed 2026-W34 at the one-hour mark with no
# manifest written and the instance left billing. Assert on the document
# parameter, not on a module global: the whole failure was a value that
# was never sent.


def _execution_timeout(module):
    return module.ssm.send_command.call_args.kwargs["Parameters"]["executionTimeout"]


def test_ssm_execution_timeout_is_sent_as_a_document_parameter(load_orchestrator):
    module = load_orchestrator(SSM_EXECUTION_TIMEOUT_SECONDS="7200")

    assert module.SSM_EXECUTION_TIMEOUT_SECONDS == 7200
    module.lambda_handler({"source": "scheduler"}, _Context())
    # SSM document parameters are lists of strings, not ints.
    assert _execution_timeout(module) == ["7200"]


def test_ssm_execution_timeout_defaults_well_clear_of_the_run(load_orchestrator):
    """The default has to beat the real runtime with room to spare. A
    2026-W34-shaped run takes about 2h10m, so anything at or below the
    3600 s document default reproduces the bug."""
    module = load_orchestrator()

    assert module.SSM_EXECUTION_TIMEOUT_SECONDS == 21600
    module.lambda_handler({"source": "scheduler"}, _Context())
    assert _execution_timeout(module) == ["21600"]


def test_ssm_execution_timeout_falls_back_when_the_variable_is_empty(load_orchestrator):
    """Same tostring() blanking hazard as the delivery timeout: an unset
    tfvar renders "" rather than dropping the variable, and int("") is an
    init-time failure with no handler running to explain it."""
    module = load_orchestrator(SSM_EXECUTION_TIMEOUT_SECONDS="")

    assert module.SSM_EXECUTION_TIMEOUT_SECONDS == 21600
    module.lambda_handler({"source": "scheduler"}, _Context())
    assert _execution_timeout(module) == ["21600"]


def test_send_command_still_carries_the_wrapper_invocation(load_orchestrator):
    """Guard the regression the refactor above could cause: `commands`
    and `executionTimeout` now share the Parameters dict, so a careless
    edit could send the ceiling and drop the thing being run."""
    module = load_orchestrator()

    module.lambda_handler({"source": "scheduler"}, _Context())
    params = module.ssm.send_command.call_args.kwargs["Parameters"]
    assert len(params["commands"]) == 1
    assert "run-weekly.sh" in params["commands"][0]


def test_dispatch_comment_carries_the_reaper_ownership_signal(load_orchestrator):
    """meridian-reaper decides whose boot an instance is by matching this
    Comment against DISPATCH_COMMENT_MATCH in its own environment.

    The coupling is invisible from either side and it fails silently in
    the safe direction: rename the Comment here and the reaper stops
    recognising meridian's own dispatches, concludes every running
    instance belongs to specter, and quietly never reaps anything again.
    Nothing errors, no alarm fires, and the backstop is gone. Pin the
    substring so a rename has to come here and read this."""
    module = load_orchestrator()

    module.lambda_handler({"source": "scheduler"}, _Context())
    comment = module.ssm.send_command.call_args.kwargs["Comment"]
    assert "meridian weekly pipeline" in comment


# ---------- everything else still alerts ----------------------------


def test_non_retryable_start_error_is_not_retried_but_alerts(orch):
    orch.ec2.start_instances.side_effect = _client_error("UnauthorizedOperation")

    with pytest.raises(ClientError):
        orch.lambda_handler({"source": "scheduler"}, _Context())

    assert orch.ec2.start_instances.call_count == 1
    assert any("orchestrator failed" in s for s in _alert_subjects(orch))


def test_readiness_timeout_alerts_and_stops_instance(orch):
    orch.ec2.describe_instance_status.return_value = {"InstanceStatuses": []}

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "ready_timeout"
    assert any("failed to become ready" in s for s in _alert_subjects(orch))
    orch.ec2.stop_instances.assert_called_once()


def test_send_command_failure_alerts_and_stops_instance(orch):
    orch.ssm.send_command.side_effect = _client_error("AccessDenied", "SendCommand")

    result = orch.lambda_handler({"source": "scheduler"}, _Context())

    assert result["status"] == "send_command_failed"
    assert any("send_command failed" in s for s in _alert_subjects(orch))
    orch.ec2.stop_instances.assert_called_once()


def test_readiness_wait_respects_a_short_invocation_deadline(orch):
    """A near-exhausted invocation must give up, not get killed mid-wait."""
    orch.ec2.describe_instance_status.return_value = {"InstanceStatuses": []}
    started = orch.time.monotonic()

    result = orch.lambda_handler({"source": "scheduler"}, _Context(remaining_seconds=90))

    assert result["status"] == "ready_timeout"
    assert orch.time.monotonic() - started < orch.INSTANCE_READY_TIMEOUT_SECONDS


# ---------- the late window (methodology #late-runs) -----------------
#
# 2026-W48: slot Monday 2026-11-30 10:00 UTC (04:00 CST), cutoff Thursday
# 2026-12-03 10:00 UTC. The scheduled run for it failed on capacity, which
# is what these tests replay.

from datetime import datetime as _dt
from datetime import timedelta as _td
from datetime import timezone as _tz

_W48_SLOT = _dt(2026, 11, 30, 10, 0, tzinfo=_tz.utc)


def _late_ready(module, *, state: str = "stopped", manifest: bool = False,
                dispatches: int = 0) -> None:
    key = "meridian/manifests/2026-W48.json"
    module.s3.list_objects_v2.return_value = (
        {"KeyCount": 1, "Contents": [{"Key": key}]} if manifest else {"KeyCount": 0}
    )
    module.ssm.list_command_invocations.return_value = {
        "CommandInvocations": [
            {"Comment": "meridian weekly pipeline (fire-and-forget)"}
        ] * dispatches + [{"Comment": "meridian reaper idleness probe"}],
    }
    module.ec2.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": state}}]}]
    }


def test_window_constants_match_the_package(orch):
    """The Lambda cannot import meridian.sampling.weeks, so it carries
    copies. They must not drift: the site's late banner, the publish
    workflow's lost verdict and this function's retries all have to
    agree on when a week's window opens and closes."""
    from meridian.sampling import weeks

    mod = orch
    assert mod.SLOT_TIMEZONE == weeks.SLOT_TIMEZONE
    assert mod.SLOT_HOUR == weeks.SLOT_HOUR
    assert mod.LATE_WINDOW_HOURS == weeks.LATE_WINDOW_HOURS
    assert mod.LATE_THRESHOLD_HOURS == weeks.LATE_THRESHOLD_HOURS
    for year, last in ((2026, 53), (2027, 52)):
        for n in range(1, last + 1):
            wk = f"{year}-W{n:02d}"
            assert mod._scheduled_slot(wk) == weeks.scheduled_slot(wk), wk
            assert mod._late_cutoff(wk) == weeks.late_cutoff(wk), wk
    t = _dt(2026, 1, 1, tzinfo=_tz.utc)
    while t.year < 2028:
        assert mod._target_week_id(t) == weeks.sampling_week_for(t), t
        t += _td(hours=13)


def test_slot_fallback_without_tz_data_matches(orch, monkeypatch):
    """The Lambda runtime may lack tz data; the DST fallback must give the
    same slot for every Monday."""
    import sys

    from meridian.sampling import weeks

    monkeypatch.setitem(sys.modules, "zoneinfo", None)  # import now fails
    for year, last in ((2026, 53), (2027, 52), (2031, 52)):
        for n in range(1, last + 1):
            wk = f"{year}-W{n:02d}"
            monkeypatch.delitem(sys.modules, "zoneinfo")
            want = weeks.scheduled_slot(wk)
            monkeypatch.setitem(sys.modules, "zoneinfo", None)
            assert orch._scheduled_slot(wk) == want, wk


def test_scheduled_dispatch_names_its_week(orch, monkeypatch):
    """The wrapper used to derive the week from its own clock with
    "yesterday". The orchestrator now passes it explicitly, so a late run
    cannot label itself with the new week."""
    orch.lambda_handler({"source": "scheduler"}, _Context())
    cmd = orch.ssm.send_command.call_args.kwargs["Parameters"]["commands"][0]
    assert f"WEEK={orch._target_week_id()} " in cmd


@pytest.mark.parametrize("now", [
    _W48_SLOT - _td(hours=6),            # before the slot: next week's turf
    _W48_SLOT + _td(minutes=30),         # racing the scheduled run's retries
    _W48_SLOT + _td(hours=72),           # the cutoff itself
    _W48_SLOT + _td(hours=80),           # Thursday afternoon
])
def test_late_retry_outside_the_window_does_nothing(orch, now):
    _late_ready(orch)
    result = orch._late_retry({"source": "late-retry"}, _Context(), now=now)
    assert result["status"] == "outside_window"
    orch.ec2.start_instances.assert_not_called()
    orch.sns.publish.assert_not_called()


def test_late_retry_leaves_a_finished_week_alone(orch):
    _late_ready(orch, manifest=True)
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result["status"] == "already_sampled"
    orch.ec2.start_instances.assert_not_called()
    kwargs = orch.s3.list_objects_v2.call_args.kwargs
    assert kwargs["Prefix"] == "meridian/manifests/2026-W48.json"


def test_late_retry_respects_the_dispatch_cap(orch):
    _late_ready(orch, dispatches=orch.MAX_DISPATCHES_PER_WEEK)
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result["status"] == "dispatch_cap"
    orch.ec2.start_instances.assert_not_called()
    # Counted from an hour before the slot, so the scheduled run counts.
    flt = orch.ssm.list_command_invocations.call_args.kwargs["Filters"][0]
    assert flt == {"key": "InvokedAfter", "value": (_W48_SLOT - _td(hours=1)).isoformat()}


@pytest.mark.parametrize("state", ["running", "pending", "stopping"])
def test_late_retry_never_touches_a_busy_instance(orch, state):
    _late_ready(orch, state=state)
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result == {**result, "status": "busy", "state": state}
    orch.ec2.start_instances.assert_not_called()
    orch.sns.publish.assert_not_called()


def test_late_retry_capacity_failure_is_quiet(orch):
    """An ongoing capacity outage is the normal reason this runs. Eight
    retries a day must not mean eight emails a day, an Errors alarm, or
    an async retry."""
    _late_ready(orch)
    orch.ec2.start_instances.side_effect = _client_error("InsufficientInstanceCapacity")
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result["status"] == "capacity_unavailable"
    orch.sns.publish.assert_not_called()
    orch.ssm.send_command.assert_not_called()
    orch.s3.put_object.assert_not_called()


def test_late_retry_dispatches_the_missing_week_and_says_so(orch):
    _late_ready(orch, dispatches=1)  # the failed scheduled run
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20, minutes=30))
    assert result["status"] == "dispatched"
    assert result["week_id"] == "2026-W48"
    cmd = orch.ssm.send_command.call_args.kwargs["Parameters"]["commands"][0]
    assert "WEEK=2026-W48 " in cmd and "WE_OWN_LIFECYCLE=1" in cmd
    # The reaper must still recognise the boot as meridian's.
    assert orch.ssm.send_command.call_args.kwargs["Comment"] == orch.DISPATCH_COMMENT
    subjects = _alert_subjects(orch)
    assert subjects == ["[meridian] late run started for 2026-W48, 20.5h after its slot"]
    assert all(s.isascii() and s.isprintable() for s in subjects)


def test_late_retry_ready_timeout_records_alerts_and_stops(orch):
    _late_ready(orch)
    orch.ec2.describe_instance_status.return_value = {"InstanceStatuses": []}
    result = orch._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result["status"] == "ready_timeout"
    orch.ec2.stop_instances.assert_called_once()
    assert _failure_record(orch)["week_id"] == "2026-W48"
    assert any("failed to become ready" in s for s in _alert_subjects(orch))


def test_late_retry_unexpected_error_alerts_and_raises(orch, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(orch, "_late_retry", boom)
    with pytest.raises(RuntimeError):
        orch.late_retry_handler({"source": "late-retry"}, _Context())
    assert _alert_subjects(orch) == ["[meridian] late retry failed"]


def test_late_retry_without_a_bucket_does_not_guess(load_orchestrator):
    module = load_orchestrator(ARCHIVE_BUCKET="")
    _late_ready(module)
    result = module._late_retry({}, _Context(), now=_W48_SLOT + _td(hours=20))
    assert result["status"] == "no_bucket"
    module.ec2.start_instances.assert_not_called()


def test_capacity_alert_points_at_the_late_window(orch):
    orch.ec2.start_instances.side_effect = _client_error("InsufficientInstanceCapacity")
    with pytest.raises(orch.CapacityUnavailable):
        orch.lambda_handler({"source": "scheduler"}, _Context())
    body = json.loads(orch.sns.publish.call_args_list[0].kwargs["Message"])
    assert "meridian-late-retry" in body["reason"]
    assert "no-backfill" not in body["reason"]
