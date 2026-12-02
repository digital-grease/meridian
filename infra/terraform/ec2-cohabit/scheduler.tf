# EventBridge Scheduler — newer than EventBridge Rules, supports
# IANA timezones natively (no DST math), and is the AWS-recommended
# replacement for cron-style scheduled rules.

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    # Tighten via SourceAccount to prevent the deputy-confused problem.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "meridian-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler_invoke" {
  statement {
    effect  = "Allow"
    actions = ["lambda:InvokeFunction"]
    # All five scheduled functions run under this one role: the Monday
    # orchestrator, the Tuesday dead man's switch (canary.tf), the
    # hourly instance reaper (reaper.tf), the Sunday provider probe
    # (provider_probe.tf) and the three-hourly late retry (late_retry.tf). The policy resource keeps its
    # original "invoke-orchestrator" name so adding to it does not churn
    # an inline policy that predates it; the name is now narrower than
    # the grant.
    #
    # A function missing from this list does not fail loudly. The
    # schedule applies cleanly, fires on time, and is denied at invoke,
    # so the symptom is a watchdog that has simply never run. Add the
    # ARN in the same change that adds the schedule.
    resources = [
      aws_lambda_function.orchestrator.arn,
      aws_lambda_function.canary.arn,
      aws_lambda_function.reaper.arn,
      aws_lambda_function.provider_probe.arn,
      aws_lambda_function.late_retry.arn,
    ]
  }
}

resource "aws_iam_role_policy" "scheduler_invoke" {
  name   = "invoke-orchestrator"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler_invoke.json
}

resource "aws_scheduler_schedule" "weekly" {
  name = "meridian-weekly"
  flexible_time_window {
    mode = "OFF"
  }
  schedule_expression          = var.schedule_cron
  schedule_expression_timezone = var.schedule_timezone

  target {
    arn      = aws_lambda_function.orchestrator.arn
    role_arn = aws_iam_role.scheduler.arn
    # Empty payload — the Lambda doesn't read it. Keeps logs uncluttered.
    input = jsonencode({ source = "scheduler" })

    retry_policy {
      # SCOPE: this covers Scheduler's own DELIVERY failures only —
      # throttling, or a 5xx from the Lambda Invoke API. It does NOT
      # retry a function error. Scheduler invokes Lambda asynchronously
      # and gets a 202 the instant Lambda accepts the event, so a
      # handler that raises still looks like a successful delivery here.
      #
      # Verified the hard way: during the 2026-W30/W31 capacity outage
      # this policy was set to 1 retry, the handler raised both weeks,
      # and CloudWatch recorded exactly one Invocation each Monday. The
      # retry never fired.
      #
      # Function-error retries live on the async-invoke config in
      # lambda.tf. Change them there, not here.
      #
      # These values are generous because delivery retries are cheap and
      # idempotent at this point in the flow (nothing has started yet).
      # The event-age cap keeps a late delivery from starting a run so
      # close to the 18:00 UTC publish read that it cannot finish (a 3h
      # cap plus the ~3.5h run fits before it).
      maximum_retry_attempts       = 4
      maximum_event_age_in_seconds = 10800
    }
  }
}
