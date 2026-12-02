# Late retries: the automatic half of the late-run rule.
#
# Methodology #late-runs, meridian/sampling/weeks.py: a week whose
# scheduled run fails for an operational reason may still be sampled up
# to 72 hours after its slot (Monday 04:00 America/Chicago). Until this
# existed the only retry was the orchestrator's own: three attempts inside
# about 15 minutes, which a capacity outage outlasts every time. 2026-W30,
# 2026-W31 and 2026-W48 were each lost that way.
#
# Same code as meridian-orchestrator (one zip, a second handler), as a
# SEPARATE function, deliberately:
#
#   - meridian-orchestrator-errors (sns.tf) keeps meaning "the scheduled
#     run broke". A late retry that finds capacity still missing is the
#     expected state of an outage and returns quietly; it must not page.
#   - The Tuesday dead man's switch (canary.tf) watches the
#     orchestrator's Invocations. Retries firing every three hours on the
#     same function would make a deleted weekly schedule invisible.
#   - The orchestrator's async-retry config (2 retries) is wrong here:
#     the next retry is three hours away anyway.
#
# What it does on each firing (late_retry_handler in lambda/orchestrator.py):
# nothing, unless the week's window is open, its manifest is not in S3,
# fewer than max_dispatches_per_week runs have been dispatched for it,
# and the instance is stopped. Then it starts the instance and dispatches
# the wrapper with WEEK=<the week>, exactly like the scheduled run, and
# sends one alert saying so. The publish workflow picks the week up at its
# next scheduled run (daily through Friday, weekly-pipeline.yml).

resource "aws_lambda_function" "late_retry" {
  function_name = "meridian-late-retry"
  role          = aws_iam_role.lambda.arn
  runtime       = "python3.12"
  handler       = "orchestrator.late_retry_handler"

  filename         = data.archive_file.orchestrator.output_path
  source_code_hash = data.archive_file.orchestrator.output_base64sha256

  # Same reasoning as the orchestrator: a short start budget, then up to
  # 600 s of readiness wait, then the dispatch.
  timeout     = 900
  memory_size = 256

  environment {
    variables = {
      INSTANCE_ID                   = local.instance_id
      WRAPPER_SCRIPT_PATH           = var.wrapper_script_path
      SNS_TOPIC_ARN                 = aws_sns_topic.alerts.arn
      SSM_COMMAND_TIMEOUT_SECONDS   = tostring(var.ssm_command_timeout_seconds)
      SSM_EXECUTION_TIMEOUT_SECONDS = tostring(var.ssm_execution_timeout_seconds)
      # Required here, unlike on the orchestrator: without the archive the
      # function cannot tell a finished week from a missing one, and it
      # refuses to guess (status "no_bucket").
      ARCHIVE_BUCKET                  = var.archive_bucket_name
      ARCHIVE_BUCKET_PREFIX           = var.archive_bucket_prefix
      LATE_RETRY_START_BUDGET_SECONDS = tostring(var.late_retry_start_budget_seconds)
      MAX_DISPATCHES_PER_WEEK         = tostring(var.max_dispatches_per_week)
    }
  }
}

resource "aws_cloudwatch_log_group" "late_retry" {
  name              = "/aws/lambda/${aws_lambda_function.late_retry.function_name}"
  retention_in_days = 90
}

# No async retries: the schedule is the retry. on_failure covers a failure
# before the handler body runs (import error, init timeout), where the
# handler's own alert cannot.
resource "aws_lambda_function_event_invoke_config" "late_retry" {
  function_name                = aws_lambda_function.late_retry.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 3600

  destination_config {
    on_failure {
      destination = aws_sns_topic.alerts.arn
    }
  }
}

resource "aws_scheduler_schedule" "late_retry" {
  name = "meridian-late-retry"
  flexible_time_window {
    mode = "OFF"
  }
  # Every three hours at :30, Monday to Thursday, in the same zone as the
  # weekly schedule. Firings before the slot, within an hour after it, or
  # after the cutoff (Thursday 04:00 local) return "outside_window"
  # without touching anything, so the expression does not need to encode
  # the window exactly. The first useful firing is Monday 06:30, the last
  # Thursday 03:30.
  schedule_expression          = var.late_retry_cron
  schedule_expression_timezone = var.schedule_timezone

  target {
    arn      = aws_lambda_function.late_retry.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ source = "late-retry" })

    retry_policy {
      # Delivery failures only (see the weekly schedule in scheduler.tf).
      # A firing delivered an hour late is close enough to the next one
      # that dropping it costs nothing.
      maximum_retry_attempts       = 2
      maximum_event_age_in_seconds = 3600
    }
  }
}

# An exception the handler did not expect: a bug, or an AWS error outside
# the outcomes it returns quietly. Not a capacity failure, which never
# raises here.
resource "aws_cloudwatch_metric_alarm" "late_retry_errors" {
  alarm_name          = "meridian-late-retry-errors"
  alarm_description   = "meridian-late-retry raised. Check /aws/lambda/meridian-late-retry; the week's late window may need a manual run (scripts/ec2-runbook.md, Late window)."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.late_retry.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
