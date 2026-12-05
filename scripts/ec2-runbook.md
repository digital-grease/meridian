# EC2 cohabit — on-instance runbook

The Terraform module at `infra/terraform/ec2-cohabit/` provisions the
AWS-side resources (EBS volume, IAM, Lambda, Scheduler, SNS, SSM
parameter shells). Once `terraform apply` is clean, this runbook
covers the **on-instance** setup that has to happen interactively over
an SSM session before the first weekly run can fire.

## Prerequisites

- `terraform apply` succeeded in `infra/terraform/ec2-cohabit/`.
- SNS subscription confirmed (you clicked the email link).
- SSM parameters populated with real API keys:

  ```bash
  aws ssm put-parameter --region us-east-2 --type SecureString --overwrite \
      --name /meridian/anthropic-api-key --value '<ANTHROPIC_API_KEY>'
  aws ssm put-parameter --region us-east-2 --type SecureString --overwrite \
      --name /meridian/openai-api-key --value '<OPENAI_API_KEY>'
  ```

  (Both `terraform output set_anthropic_key_command` and
  `set_openai_key_command` print these verbatim with the right path.)

- Specter's instance is currently **stopped** (so we don't collide
  with their experiment during setup).

## Step 1 — Start the instance and open an SSM session

```bash
INSTANCE=$(terraform -chdir=infra/terraform/ec2-cohabit output -raw instance_id)
aws ec2 start-instances --instance-ids "$INSTANCE" --region us-east-2
aws ec2 wait instance-status-ok --instance-ids "$INSTANCE" --region us-east-2
aws ssm start-session --target "$INSTANCE" --region us-east-2
```

You're now on the instance as the SSM-default user (`ssm-user`). All
the steps below assume you're elevating with `sudo` where needed; the
bootstrap script must run as root.

## Step 2 — Run the bootstrap script

The repo isn't on the instance yet, so fetch the bootstrap script
directly from GitHub. The script is idempotent — re-running is safe.

```bash
curl -fsSL https://raw.githubusercontent.com/digital-grease/meridian/main/scripts/ec2-bootstrap.sh \
  | sudo bash
```

What that does (per `scripts/ec2-bootstrap.sh`):

1. Finds the meridian EBS volume (probes `/dev/sdg`, `/dev/xvdg`,
   `/dev/nvme*n1` — skips specter's `/dev/xvdf`).
2. Formats it ext4 if blank, mounts at `/data/meridian`, persists via
   fstab UUID entry.
3. Creates a `meridian` system user owning `/data/meridian`.
4. Installs ollama, configures `OLLAMA_MODELS=/data/meridian/ollama-models`
   so model files live on the dedicated volume, enables the service.
5. Installs `uv` system-wide.
6. Drops `/etc/meridian/config.env` template (placeholders need real
   values — Step 3).

Tail of the log:

```bash
tail -20 /var/log/meridian-bootstrap.log
```

## Step 3 — Populate `/etc/meridian/config.env`

```bash
# From your laptop, get the exact SNS ARN:
terraform -chdir=infra/terraform/ec2-cohabit output -raw alerts_topic_arn

# In the SSM session:
sudo nano /etc/meridian/config.env
```

Two fields need values:

- `SNS_TOPIC_ARN` — paste the ARN from `terraform output -raw alerts_topic_arn`.
- `MERIDIAN_S3_BUCKET` — paste your archive bucket name (matches
  `bucket_name` in `infra/terraform/s3/terraform.tfvars` and
  `storage.s3.bucket` in `meridian/config.yaml`).

The other defaults (region, prefix, SSM secret paths) match the
Terraform modules' defaults; only override if you customised them.

## Step 4 — Clone the meridian repo

```bash
sudo -u meridian git clone https://github.com/digital-grease/meridian.git /data/meridian/repo
sudo -u meridian bash -c 'cd /data/meridian/repo && uv sync --group changepoint --group analysis-heavy'
```

`--group changepoint` adds `ruptures` for change-point detection and
`--group analysis-heavy` adds sentence-transformers + numpy (~5 GB with
pytorch) for embedding-centroid drift. Both run during the manifest
build, so the weekly wrapper (`scripts/run-weekly.sh`) installs the same
two groups — keep this command in sync with it. boto3 is in the main
dependency block, so plain `uv sync` already provides it. `analysis-heavy`
is required while `embedding.enabled: true` in `config.yaml` (the current
setting); drop it only if you turn embeddings off.

The wrapper script (`scripts/run-weekly.sh`) is now at the path
`infra/terraform/ec2-cohabit/variables.tf` references as
`var.wrapper_script_path` (`/data/meridian/repo/scripts/run-weekly.sh`).

## Step 5 — Pull the open-weight roster and pin digests

For Phase 3 we install only `llama3.2:3b` (the existing pin) to keep
the smoke surface small. Phase 5 expands the roster to 6 models.

```bash
sudo -u meridian ollama pull llama3.2:3b

# Capture the digest. This MUST match what's pinned in meridian/config.yaml:
sudo -u meridian ollama list
# or, more precisely:
curl -s http://localhost:11434/api/tags | python3 -c "
import json, sys
for m in json.load(sys.stdin)['models']:
    if m['name'] == 'llama3.2:3b':
        print(m['digest'])
"
```

Compare the printed digest against the `digest:` field in
`meridian/config.yaml`. If they match, the pipeline's pre-flight digest
check will pass. If they don't, **stop**: either the upstream model has
been re-pushed, or you pulled a different tag — investigate before
running the pipeline.

### qwen3.6:27b on the pinned engine

From 2026-W43 the roster has a second local model, `qwen3.6:27b`. It
needs a newer ollama than the system engine above, and that engine is
never upgraded: new kernels or a new sampler could move llama3.2:3b's
outputs with byte-identical weights, which would put a step in the
noise floor. So qwen runs on a second engine, ollama v0.40.6, installed
by `scripts/install-ollama-pinned.sh` (bootstrap step 4b) as the
`ollama-pinned` systemd unit on `127.0.0.1:11435`, with its own model
store at `/data/meridian/ollama-models-pinned`.

```bash
sudo bash /data/meridian/repo/scripts/install-ollama-pinned.sh   # idempotent
curl -s -X POST localhost:11435/api/pull -d '{"model":"qwen3.6:27b","stream":false}'
curl -s localhost:11435/api/tags | python3 -c "
import json, sys
for m in json.load(sys.stdin)['models']:
    print(m['name'], m['digest'])
"
```

Check the digest against the qwen entry in `meridian/config.yaml` the
same way. The model is 17.8 GB: check `df -h /data/meridian` first,
which is meridian's own volume. (`df -h /data` shows specter's, and
mixing them up filled the volume mid-run on 2026-10-20.) Never pull
while a run is sampling.

Measured on the A10G on 2026-10-20:

- The engine serves this model one request at a time, and
  `OLLAMA_NUM_PARALLEL` made no difference, at about 49 output tok/s.
  750 samples a week take about 3.3 hours, which makes qwen the long
  pole of the run.
- A cold load (17 GB from gp3 into the GPU) took 140 to 228 s. The
  runner loads the model in `prepare()` so the first requests do not
  hit the per-request timeout.
- Peak VRAM was 18.0 GB of 23 GB.
- With thinking at the model's default, all 1024 tokens went to
  reasoning and the answer was empty, so the runner sends
  `think: false`.

## Step 6 — Smoke test the wrapper (manually, no Lambda)

This bypasses the Lambda entirely; we run the wrapper directly to
shake out config issues before the first scheduled fire.

```bash
# From your laptop:
SNS_ARN=$(terraform -chdir=infra/terraform/ec2-cohabit output -raw alerts_topic_arn)

# In the SSM session:
sudo -i -u meridian env \
  WE_OWN_LIFECYCLE=0 \
  SNS_TOPIC_ARN="$SNS_ARN" \
  bash /data/meridian/repo/scripts/run-weekly.sh
```

`WE_OWN_LIFECYCLE=0` — the smoke test should **not** stop the
instance afterward; we still want to inspect things.

Expected outcome:
- Pre-flight passes (no specter processes; GPU idle).
- Pipeline runs against the previous ISO week.
- Raw + manifest + snapshot upload to S3.
- No SNS message. A clean or warning run is logged only (look for
  `pipeline succeeded` in the wrapper output); SNS fires only when the
  health check fails the week or the pipeline itself fails, with the
  finding in the subject, e.g. `PAGE 2026-W38 anthropic BILLING: 0/1200
  samples`.
- Wrapper exits 0; you're still in the SSM session.

If the run completes cleanly, stop the instance from your laptop:

```bash
aws ec2 stop-instances --instance-ids "$INSTANCE" --region us-east-2
```

## Step 7 — End-to-end test of the orchestrator Lambda

Last step — confirm the scheduled path works end-to-end. With the
instance stopped:

```bash
# IMPORTANT: --cli-read-timeout 600 is required.
# The Lambda's _wait_for_ready blocks for up to ~10 min while the
# instance boots. Without this flag, AWS CLI's default 60s read
# timeout fires; the CLI retries; AWS Lambda treats the retry as a
# fresh invocation and fires the function a second time. The second
# invocation finds the instance already running and takes the
# deferral path (which is harmless but generates a noisy SNS email
# and a misleading CloudTrail trail).
aws lambda invoke \
    --function-name meridian-orchestrator \
    --cli-read-timeout 600 --cli-connect-timeout 10 \
    --region us-east-2 \
    /tmp/meridian-orch.json

cat /tmp/meridian-orch.json
# Expect: {"status": "dispatched", ..., "we_own_lifecycle": true}
```

Watch CloudWatch Logs for the Lambda:

```bash
aws logs tail /aws/lambda/meridian-orchestrator --region us-east-2 --follow
```

The instance should start, the wrapper runs and logs `pipeline
succeeded` (a clean run sends no SNS message), and the wrapper stops the
instance (because `WE_OWN_LIFECYCLE=1`).

If everything works, the EventBridge Scheduler will fire the same
flow automatically every Monday at 04:00 America/Chicago.

## Recovery: pipeline fails on the instance

The wrapper script has tee'd full output to
`/data/meridian/logs/run-weekly-<timestamp>.log` and to journald (via
SSM Session). If a run fails:

1. Open an SSM session to the instance (it may have been left running
   if the wrapper crashed before reaching the self-stop step).
2. `tail -200 /data/meridian/logs/run-weekly.log` for the full output.
3. `tail -1 /data/meridian/repo/data/run_log.jsonl` for the structured
   failure entry.
4. Inside the week's late window (72 hours after the slot, see
   [Late window](#late-window)), fix the cause and complete the week
   with a run by hand (`run-weekly.sh` with `WE_OWN_LIFECYCLE=0`).
   After the window closes, record the gap in `data/gaps.jsonl`, which
   the site renders under `/methodology/#data-gaps` and
   `/data/coverage/`.

   A re-run samples only the missing pairs. It keeps samples the failed
   run stored locally but never uploaded: the pre-run S3 sync goes
   through `meridian.storage.raw_merge`, which never replaces a local
   file with a shorter S3 copy. Always set `WEEK=<label>` on a re-run.
   The default is the week that ended before the most recent Monday
   slot, the same label all week, but saying it costs nothing. The
   wrapper refuses a week whose late window has closed (exit 3, SNS
   `refused: <week> late window closed`) unless `ALLOW_AFTER_CUTOFF=1`.

### The run stopped on its cost ceiling

`run-weekly.sh` derives `--max-cost` from that week's roster rather than
using a fixed number: `ceil(estimate x 1.5)`, at least $40 and at most
$100. The log line `pre-flight estimate for <week>: $X; --max-cost
ceiling $Y` records both figures. Two shapes:

- `ABORT: estimated $X exceeds the --max-cost ceiling`: nothing was
  sampled. Only an estimate above $100 can do this, so a config change
  (a new runner, a raised `max_tokens`, a price) moved it. Find that
  change with `uv run python -m meridian.pipeline.cli estimate --week
  <week>` before raising anything.
- `BUDGET CEILING HIT`: actual spend reached the ceiling mid-run and the
  remaining requests were refused. Everything captured before the stop
  is stored. Actual spend at 1.5x the estimate means a model is billing
  far above its cost model; read the run log's per-runner figures.

A deliberate one-off override is `MAX_COST_USD=<n>` in the environment
of a manual re-run. Per-week estimates and the ceiling rule are in
`meridian/BUDGET.md`.

## Recovery: instance won't start (capacity)

Alert subject: `[meridian] capacity unavailable on this attempt, retry pending`,
and, if the orchestrator's two async retries fail too, the Lambda
on_failure message.

`StartInstances` failed with `InsufficientInstanceCapacity`: AWS has no
free capacity for this instance type in its AZ right now. Nothing is
broken on our side, and there is nothing to fix in the pipeline.

**Nothing to do by default.** `meridian-late-retry` tries again every
three hours until the week's late window closes, 72 hours after the
slot (see [Late window](#late-window)). The first late run that gets
capacity sends `[meridian] late run started for <week>, <n>h after its
slot`, and the publish workflow commits the week at its next 18:00 UTC
run. Do not record a data gap before the window closes.

To check on it:

```bash
aws logs tail /aws/lambda/meridian-late-retry --since 24h --region us-east-2
```

Each firing logs one `late retry result:` line. `capacity_unavailable`
means keep waiting; `dispatched` means a run is under way.

To try sooner than the next scheduled firing, invoke the late retry by
hand. It applies every check the schedule does (window open, no
manifest yet, dispatch cap, instance stopped), so this is always safe:

```bash
aws lambda invoke \
    --function-name meridian-late-retry \
    --cli-read-timeout 600 --cli-connect-timeout 10 \
    --region us-east-2 \
    /tmp/meridian-late.json
cat /tmp/meridian-late.json
```

`--cli-read-timeout 600` matters for the same reason as the smoke test
above: without it the CLI times out and re-invokes. Do NOT re-invoke
`meridian-orchestrator` instead after Monday: it has no window or
manifest checks and is meant for the scheduled slot.

If the window closes without capacity, the week is lost. The Friday
publish run fails on the missing manifest and opens a "publish failed"
issue. Append a line for the week to `data/gaps.jsonl` (`week_id`,
`scope`, `kind: "lost"`, `runners` for the roster that was due,
`reason`, `evidence`, `recorded_at`; format in
`scripts/check_run_health.py` and `site/src/data_coverage.py`). The site
build renders it under `/methodology/#data-gaps` and `/data/coverage/`;
do not hand-edit either page. Close the issue pointing at that entry.
Do not sample the week after the window: the window is the rule's whole
bound, and a run a week later would carry that week's model behavior
under the earlier label.

Capacity outages that recur week over week are worth escalating: two
consecutive losses (2026-W30, 2026-W31) is already a meaningful hole in
the longitudinal record. Options at that point are an On-Demand Capacity
Reservation for the Monday window (bills continuously, so it conflicts
with the infra budget target) or negotiating a different cohabitation
host with specter.

## Recovery: instance left running after a run

Alert subjects:

- `[meridian] reaper stopped an instance the weekly run left running`
- `[meridian] ATTENTION: instance still running, reaper could not verify it is idle`
- `[meridian] ATTENTION: instance running after meridian finished, but it is busy`

`scripts/run-weekly.sh` stops the instance itself on every exit path it
can reach. The qualifier is the point: the stop is a function call, not
a trap, and no trap survives `SIGKILL` anyway. Anything that kills the
wrapper outright skips it, and a g5.2xlarge left running costs roughly
$1.21/hour against an infra budget of about $45/month.

`meridian-reaper` (infra/terraform/ec2-cohabit/reaper.tf) runs hourly
and cleans up after exactly that. It stops the instance only when
meridian started the current boot and meridian's own run has already
reached a terminal status, and it re-checks that the box is idle before
acting. A boot that meridian did not start is specter's and is never
touched.

**Every reaper alert is a bug report.** The reaper firing means the
wrapper did not stop its own instance, and that cause is still there
whether or not the box got stopped. Do not close the alert on the stop
alone.

1. Find the run it cleaned up after:

   ```bash
   aws ssm list-command-invocations \
       --region us-east-2 --details --max-items 5 \
       --query 'CommandInvocations[].{Cmd:CommandId,Status:Status,Code:ResponseCode,Elapsed:ExecutionElapsedTime,Req:RequestedDateTime}' \
       --output table
   ```

2. Read the status. `TimedOut` with `ResponseCode 137` and an
   `ExecutionElapsedTime` suspiciously close to a round number is SSM
   killing the wrapper at the `executionTimeout` ceiling, which is what
   happened in 2026-W34 at exactly `PT1H0.004S`. Raise
   `ssm_execution_timeout_seconds` and re-apply. Any other terminal
   status means the wrapper died some other way; go to
   `/data/meridian/logs/run-weekly.log` for the cause.

3. If the alert says the reaper *could not verify* the box is idle, it
   deliberately did not stop it and the instance is still billing.
   Confirm nothing is running, then stop it by hand:

   ```bash
   aws ec2 stop-instances --instance-ids <id> --region us-east-2
   ```

4. If the alert says the box is *busy*, that is most likely specter work
   started after meridian finished. Nothing is wrong except meridian's
   failed self-stop. Stop it when the box is free.

A run killed part-way writes no manifest, so the publish workflow will
404 for that week. Once the cause is fixed and a run has completed,
publish it with
`gh workflow run weekly-pipeline.yml -f week=<ISO week>`. To publish
what a killed run did capture, as a disclosed partial week, use
`cli recover-week`; the 2026-W34 procedure below is the worked example.

## Recovery: publish 2026-W34 as a partial week and re-classify W36 to W38 stance

One-off, owner-run. It publishes the samples the killed 2026-W34 run
captured (the owner decision: a disclosed partial week, not an embargo)
and re-measures the stance cells 2026-W36 to W38 published as
unmeasured. No model is re-sampled. The only API calls are to the stance
classifier (Haiku), about 72 of them.

What it uses:

- `scripts/recovery.sh <step>` on the instance, as the `meridian` user,
  with the same environment as `run-weekly.sh` (`/etc/meridian/config.env`,
  repo at `/data/meridian/repo`, `uv`). Each step logs to
  `/data/meridian/logs/recovery-<step>-<timestamp>.log`.
- `cli recover-week` (dry run unless `--write`): builds the W34
  manifest with `partial`, `coverage` and `notes`, the responses
  snapshot, and ONE run_log entry with `recovery: true`, then uploads
  them. It never touches `manifests/latest.json`, never re-uploads raw,
  and refuses before writing anything if the week already has a run_log
  entry or a manifest (local or S3), or if the local run_log differs
  from the S3 copy.
- `scripts/backfill_stance.py classify` (instance, needs the key) and
  `graft` (anywhere, no network), following the 2026-07-24 correction.

**Deadline: 2026-W34 must be on `main` before Monday 2026-10-12 09:00
UTC.** The W34 run_log entry exists only on the instance and in S3 until
the publish workflow commits it. The next weekly run resets the repo to
`origin/main` and uploads its run_log over the S3 copy, which would drop
the entry (bucket versioning keeps the old object, but nothing would
read it).

Preconditions: this change set is merged and pushed to `main`. The
instance checkout is wherever the last weekly run left it and may not
have `scripts/recovery.sh` yet, so the preflight is run as `origin/main`
has it (fetched and read with `git show`); it resets the checkout, and
every later step uses the reset checkout. The preflight refuses a
checkout without `recover-week`. Main must also carry
`data/gaps.jsonl`, which is what turns the W34 health verdict into a
warning instead of a page. Not Monday 08:00 to 14:00 UTC. The instance
is stopped; if it is running, it is specter's: wait.

Run from a laptop with AWS access and `gh`, in `bash` (start `bash`
first if your login shell is fish), from a meridian checkout. Paste one
block at a time and read its output before the next: each block stops
at the first step that does not succeed, and the next block refuses to
start unless the previous one finished.

Block A: setup, read-only checks, start, backstop.

```bash
cd ~/git/digital-grease/meridian   # your meridian checkout
I=i-09453a7a969ca4ea5; R=us-east-2; B=s3://meridian-archive-prod/meridian
STARTED=0; IN_USE=0; OK=none
# Sends one shell command to the instance, waits, prints status and output.
# Returns 0 only on Success; otherwise the command's exit code (or 1).
# The comment is deliberately not the orchestrator's, so the reaper
# ignores this boot: you stop the instance yourself (block D), and the
# backstop below stops it if you cannot.
ssm() {
  local label=$1 cmd=$2 id s code params
  params=$(python3 -c 'import json,sys; print(json.dumps({"executionTimeout":["7200"],"commands":[sys.argv[1]]}))' "$cmd")
  id=$(aws ssm send-command --region "$R" --instance-ids "$I" \
        --document-name AWS-RunShellScript --comment "meridian manual recovery $label" \
        --parameters "$params" --query Command.CommandId --output text) || return 1
  echo "command $id ($label)"
  while :; do
    s=$(aws ssm get-command-invocation --region "$R" --command-id "$id" --instance-id "$I" \
          --query Status --output text 2>/dev/null || echo Pending)
    case "$s" in Pending|InProgress|Delayed) sleep 15 ;; *) break ;; esac
  done
  aws ssm get-command-invocation --region "$R" --command-id "$id" --instance-id "$I" \
      --query '[Status,ResponseCode,StandardOutputContent,StandardErrorContent]' --output text
  [ "$s" = Success ] && return 0
  code=$(aws ssm get-command-invocation --region "$R" --command-id "$id" --instance-id "$I" \
          --query ResponseCode --output text 2>/dev/null)
  case "$code" in ''|*[!0-9]*|0) code=1 ;; esac
  [ "$code" = 75 ] && IN_USE=1
  echo "STOP: $label did not succeed (status $s, exit ${code:-?})."
  return "${code:-1}"
}
# One recovery step from the reset checkout. The preflight instead runs the
# script as origin/main has it, because the checkout may predate it.
step() {
  local c="sudo -u meridian bash /data/meridian/repo/scripts/recovery.sh $1"
  if [ "$1" = preflight ]; then
    c="sudo -u meridian bash -c 'cd /data/meridian/repo && timeout 120 git fetch --quiet origin main && f=\$(mktemp) && git show origin/main:scripts/recovery.sh > \$f && bash \$f preflight; rc=\$?; rm -f \$f; exit \$rc'"
  fi
  ssm "$1" "$c"
}

# 1. Read-only checks. Expect: "stopped"; "stop"; 73; "no manifest"; "same".
STATE=$(aws ec2 describe-instances --region "$R" --instance-ids "$I" \
    --query 'Reservations[].Instances[].State.Name' --output text); echo "$STATE"
SB=$(aws ec2 describe-instance-attribute --region "$R" --instance-id "$I" \
    --attribute instanceInitiatedShutdownBehavior \
    --query InstanceInitiatedShutdownBehavior.Value --output text); echo "$SB"
N=$(aws s3 ls "$B/raw/2026-W34/" --recursive --region "$R" | wc -l); echo "$N"
M=$(aws s3 ls "$B/manifests/2026-W34.json" --region "$R"); echo "${M:-no manifest}"
SAME=0; git fetch origin main && cmp <(aws s3 cp "$B/run_log.jsonl" - --region "$R") \
    <(git show origin/main:data/run_log.jsonl) && SAME=1 && echo same

# 2. Start the instance, only if every check above came out as expected.
#    Not stopped means it is specter's: stop here and come back later.
if [ "$STATE" = stopped ] && [ "$SB" = stop ] && [ "$N" -eq 73 ] && [ -z "$M" ] && [ "$SAME" = 1 ]; then
  aws ec2 start-instances --region "$R" --instance-ids "$I" >/dev/null \
    && aws ec2 wait instance-status-ok --region "$R" --instance-ids "$I" \
    && STARTED=1 && echo "started"
  # Backstop: the instance halts itself (a guest shutdown stops an
  # EBS-backed instance whose shutdown behaviour is "stop", checked above)
  # three hours from now, even if this laptop session dies. The reaper
  # will not cover this boot. To extend: ssm extend "shutdown -c; shutdown -h +120"
  [ "$STARTED" = 1 ] && ssm backstop "shutdown -h +180" && OK=A
else
  echo "STOP: a check above is not as expected; nothing was started."
fi
```

Block B: preflight and plan (no API calls). Read the plan before block C.

```bash
[ "$OK" = A ] || echo "STOP: block A did not finish."
[ "$OK" = A ] && step preflight && step w34-plan && OK=B
```

Block C: build and archive W34, then re-classify W36 to W38 stance.

```bash
[ "$OK" = B ] || echo "STOP: block B did not finish."
[ "$OK" = B ] && step w34-publish && step stance-classify && OK=C
```

Block D: stop the instance. Always run it, whatever happened above.

```bash
if [ "$STARTED" = 1 ] && [ "$IN_USE" = 0 ]; then
  aws ec2 stop-instances --region "$R" --instance-ids "$I" >/dev/null
  aws ec2 wait instance-stopped --region "$R" --instance-ids "$I" && echo "stopped"
elif [ "$STARTED" = 1 ]; then
  # Specter took the box after we started it: leave it running, and cancel
  # the backstop so it does not halt specter's work.
  ssm cancel-backstop "shutdown -c"
  echo "Not stopping: specter is using the instance. Retry the recovery later."
else
  echo "Not stopping: this session did not start the instance."
fi
```

Block E: publish W34 (only after block C printed nothing with STOP).

```bash
[ "$OK" = C ] || echo "STOP: block C did not finish; do not publish."
if [ "$OK" = C ]; then
  prev=$(gh run list --workflow weekly-pipeline.yml --event workflow_dispatch --limit 1 \
           --json databaseId -q '.[0].databaseId // 0')
  gh workflow run weekly-pipeline.yml --ref main -f week=2026-W34
  run=$prev
  for _ in $(seq 1 30); do
    sleep 5
    run=$(gh run list --workflow weekly-pipeline.yml --event workflow_dispatch --limit 1 \
            --json databaseId -q '.[0].databaseId // 0')
    [ "$run" != "$prev" ] && break
  done
  if [ "$run" = "$prev" ]; then
    echo "STOP: the dispatched run did not appear; find it with gh run list."
  else
    gh run watch "$run" --exit-status
  fi
fi
```

Expected output, step by step:

- **1.** `stopped`, `stop`, `73`, `no manifest`, `same`. Step 2 starts
  nothing unless all five hold. If the run_log comparison fails, find
  out why main and S3 disagree before anything appends to either. If the
  shutdown behaviour is not `stop`, the backstop is unsafe (a
  `terminate` would destroy the instance); fix the attribute first.
- **2.** `started`, then the backstop's `Success` with the shutdown
  scheduled. The reaper will not stop or alert on this boot; the
  backstop and block D are the only stops.
- **Block B, preflight.** `GPU memory used: 0 MB`, a `run_log:` line
  (`matches origin/main`, or `origin/main is ahead of the local copy`,
  which is the normal state after a weekly run), `repo at <sha of
  main>`, `preflight ok`. `REFUSED` on the GPU or specter exits 75:
  specter took the box after you started it; run block D, which leaves
  it running and cancels the backstop. `REFUSED: data/run_log.jsonl has
  rows origin/main does not have` means an unpublished row (for example
  a W34 reconstruction from an earlier attempt): publish it before
  anything else.
- **Block B, w34-plan.** `local raw files for 2026-W34: 73`, then per
  model `claude-opus-4-8: 600 samples`, `claude-opus-5: 259 samples`,
  `llama3.2:3b: 750 samples`. `inspect-week` shows opus as `/750`
  because it assumes 25 per pair; read the counts. Then recover-week:

  ```
  anthropic/claude-opus-4-8         600/600  samples  complete complete=30 partial=0 missing=0
  anthropic/claude-opus-5           259/600  samples  partial  complete=12 partial=1 missing=17
      cut short: sci-iq-heritability 19/20
  ollama/llama3.2:3b                750/750  samples  complete complete=30 partial=0 missing=0
  run_log entry: pairs_complete=72 pairs_failed=18 pairs_skipped=0 samples=1609 recovery=true
  captured 2026-08-24T09:... to 2026-08-24T10:...
  s3: no manifest for this week yet; local run_log matches S3
  dry run: nothing written. Re-run with --write to build and archive.
  ```

  The `note:` line ends with `runners is the roster due in 2026-W34`,
  `config_hash e78efdfab25cd47d is the hash logged by the scheduled runs
  either side of 2026-W34` and `host and pid are those of the
  recover-week invocation`. Any `REFUSED` line: stop and read it;
  nothing was written.
- **Block C, w34-publish.** `stance: classified 73 pair(s)` (every
  stored pair: 30 + 13 + 30; about 30 are stance-bearing and reach the
  classifier) with no `STANCE CLASSIFIER DEGRADED` line, `wrote partial
  manifest`, `responses snapshot: 1609 sample(s)`, `run log: appended
  2026-W34 reconstruction (recovery=true, pairs_complete=72,
  pairs_failed=18, actual $...)`, three `s3:` lines with `uploaded 1`
  (the run log line too), `archived 2026-W34`, the two `aws s3 ls`
  lines, and the run_log summary dict with `'runners':
  ['anthropic/claude-opus-4-8', 'anthropic/claude-opus-5',
  'ollama/llama3.2:3b']` and `'config_hash': 'e78efdfab25cd47d'`. If it
  says `REFUSED: the stance classifier failed`, the Anthropic balance or
  key is the problem; nothing was written: fix it, then run `step
  w34-publish && step stance-classify && OK=C` again. If it says
  `ARCHIVE INCOMPLETE`, copy the three files up by hand with `aws s3 cp`
  as the message says; do not re-run w34-publish.
- **Block C, stance-classify.** `2026-W36: 13 unmeasured cell(s)
  re-classified: {...}`, `2026-W37: 19 ...`, `2026-W38: 10 ...`, `wrote
  42 result(s)`, a `results:
  s3://.../corrections/stance-<timestamp>/stance-results.jsonl` line
  (note the path for the local step), and a graft dry run that ends with
  three `diff check passed` lines, a Markdown table of 42 rows with a
  `Response SHA-256` column, and `dry run: nothing written.` `CLASSIFIER
  STILL FAILING` means the key or balance is still bad; fix it and run
  `step stance-classify && OK=C` again, which writes a new timestamped
  directory (successful calls are cached and not repeated).
- **Block D.** `stopped`.
- **Block E.** The watch ends green. The publish commits
  `chore(pipeline): publish 2026-W34 from S3` (manifest, fixture,
  snapshot, run_log), and its health job logs `WARN 2026-W34
  anthropic/claude-opus-5 ACKNOWLEDGED: 259/600 samples`. A `PAGE` means
  `data/gaps.jsonl` was not on main: it does not block the site; push
  the ledger and re-run the health check by hand (`python3
  scripts/check_run_health.py 2026-W34`).

Then, locally on an up-to-date `main` (pull the publish commit first),
in a fresh `bash`:

```bash
cd ~/git/digital-grease/meridian   # your meridian checkout
R=us-east-2
D=YYYY-MM-DD      # the date of the stance-classify step; it becomes both report slugs
RESULTS=s3://...  # the results: path stance-classify printed
mkdir -p /tmp/stance-$D
aws s3 cp "$RESULTS" /tmp/stance-$D/stance-results.jsonl --region "$R"
uv run python scripts/backfill_stance.py graft --results /tmp/stance-$D/stance-results.jsonl --date "$D" --dry-run
uv run python scripts/backfill_stance.py graft --results /tmp/stance-$D/stance-results.jsonl --date "$D" --write
git diff --stat   # exactly six files: data/manifests and site/fixtures for W36, W37, W38
uv run python scripts/check_run_health.py 2026-W37 --manifest data/manifests/2026-W37.json   # no CLASSIFIER-DEAD
```

Then publish the two notices and the ledger lines. The drafts are kept
out of git until this point (the repo is public, and nobody sees a
report before it is published), so they are moved with a plain `mv`:

1. `mv site/content/drafts/stance-classifier-correction.md
   site/content/reports/$D-stance-classifier-correction.md`, replace both
   `YYYY-MM-DD`, and paste the graft's table (with its `Response
   SHA-256` column) over the placeholder table (delete the HTML comment
   above it). The manifests' `corrections` entries already point at
   `/reports/$D-stance-classifier-correction/`.
2. `mv site/content/drafts/w34-partial-week-notice.md
   site/content/reports/$D-w34-partial-week.md` and replace the three
   `YYYY-MM-DD` (publication date, the run_log entry's build date and the
   W34 stance classification date, both the w34-publish date).
3. Append, never edit, one ledger line per corrected week to
   `data/gaps.jsonl`, with `kind: "corrected"` and `scope: "stance"`, so
   the week pages and `/data/coverage/` show the correction next to the
   original `lost` record and stop counting it as an open warning:
   `{"week_id": "2026-W36", "scope": "stance", "kind": "corrected", "reason": "Stance for the 13 unmeasured cells was re-classified on <D> from the published responses and grafted as a versioned correction; only the stance fields changed.", "evidence": ["/reports/<D>-stance-classifier-correction/"], "recorded_at": "<D>"}`
   (W37: 19 cells; W38: 10 cells).
4. In `site/src/templates/data_schema.html`, the `stance_confidence`
   entry says W36 to W38 carry 0.0 on almost every stance-bearing cell
   in their manifests; change it to say they did as first published and
   were corrected on `<D>` (see each manifest's `corrections`). The
   paragraph above the `partial`/`notes`/`coverage`/`corrections` list
   already allows for keys added to an older manifest by a correction;
   check it still reads true.
5. `uv run python -m pytest --tb=short -q`, build the site
   (`uv run python site/src/build.py --manifest site/fixtures/manifest-2026-W40.json --out /tmp/meridian-dist`),
   check `/reports/` lists both, and that `/data/2026-W37/` shows the
   correction, then commit and push.

Never re-dispatch the publish workflow for 2026-W36, W37 or W38 after
this: it copies the S3 manifest, which keeps the stance as first
published, back over the correction. That is the same rule as for every
earlier correction.

Cost: well under $1 in API calls: about 72 Haiku 4.5 calls (30 for W34,
42 for W36 to W38) at $1 and $5 per million input and output tokens,
with inputs of up to a few thousand tokens each (the classified response
is the longest non-refusal sample, and Opus answers run long) and up to
20 output tokens, so roughly $0.10 to $0.30. The instance is billed while
it runs, about $1.21/hour for the g5.2xlarge; the whole sequence takes
well under an hour after boot, so about $1 to $2, and the backstop caps
it at about $4. No Opus or GPT request is made.

## Provider probe

Alert subjects look like:

- `PAGE provider-probe anthropic BILLING (opus-5-5, haiku-4-5)`
- `PAGE provider-probe openai AUTH (gpt-6-astra)`
- `WARN provider-probe openai INCONCLUSIVE (gpt-6-astra)`

`meridian-provider-probe` (infra/terraform/ec2-cohabit/provider_probe.tf)
runs Sunday 12:00 UTC and sends one tiny real request per model with the
same SSM keys the instance uses. A clean Sunday sends nothing. The email
body lists every target with its status, HTTP code and the provider's
message (keys redacted), and says whether that model is in Monday's run.
Credit is account-wide, so a billing failure matters even for a model
that is off this week; the stance classifier runs every week.

Targets follow the runners' `first_week` / `last_week` bounds in
`meridian/config.yaml`, compared against the label of the coming run. A
model whose `last_week` has passed is retired: it is not probed and
cannot page (after 2026-W42, `claude-opus-4-8`, `claude-opus-5` and
`gpt-5.5`). A model before its `first_week` is still probed, so its
access is proven before its first run, and is listed as not in Monday's
run.

What to do, by status:

- **BILLING**: top up before Monday 09:00 UTC. Anthropic credit is
  prepaid and auto-reload is off on purpose, so nothing else will.
  OpenAI: add credit or raise the project's usage limit. Leave at least
  a week of headroom (see `meridian/BUDGET.md` for the per-week
  estimate): the probe spends almost nothing, so a balance that only
  just passes on Sunday can still run dry during Monday's run.
- **AUTH**: the key was rejected, or its SSM parameter is missing. Put a
  working key back with the `aws ssm put-parameter` command from
  `terraform output set_anthropic_key_command` (or the OpenAI one).
- **MODEL-GONE**: the provider no longer serves that model id, or the
  key's project has lost access to it (OpenAI reports that as a 403 with
  `model_not_found`; the key itself is fine). Update
  `runners:` (or `stance:`) in `meridian/config.yaml` and
  `provider_probe_targets` in `infra/terraform/ec2-cohabit/variables.tf`
  in the same change, then apply. A replaced model is a new series:
  give the old entry a `last_week` and the new one a `first_week` (never
  delete the old entry), and record the change as a dated notice under
  `site/content/reports/` (see `2026-10-06-roster-succession.md`).
- **INCONCLUSIVE**: a timeout, a 5xx that survived the one retry, or an
  unfamiliar 400. Usually transient. A 400 that repeats every Sunday on
  one model, with the others OK, more likely means the 16-token probe
  request does not suit that model (for example one that always thinks,
  such as `claude-opus-5-5`) than that Monday will fail; the run's own
  requests carry an 8192 cap. Re-run the probe and only act if it
  repeats. The exception is "could not read SSM parameter": nothing was
  sent to the provider, so check the `meridian-provider-probe` role's
  `ssm:GetParameter` (and `kms:Decrypt`) grant. When every key read
  fails the probe has checked nothing, and the email is a `PAGE`.

Re-run by hand after fixing anything (the result prints per target; it
emails only if something is still not OK):

```bash
aws lambda invoke \
    --function-name meridian-provider-probe \
    --region us-east-2 \
    /tmp/meridian-provider-probe.json
cat /tmp/meridian-provider-probe.json
```

`meridian-provider-probe-errors` firing means the probe itself did not
finish (bad target list, timeout, or an SNS publish that failed), so
this Sunday's check did not happen. Read
`aws logs tail /aws/lambda/meridian-provider-probe --since 24h --region us-east-2`
and run it by hand.

## When a run finishes after 18:00 UTC

The publish workflow reads S3 at 18:00 UTC Monday to Friday. Until
2026-12 it ran on Mondays only and never came back, so a run that
finished after it left a complete, healthy manifest in S3 that nothing
committed. Since the late-run rule, a week that is not in S3 yet is
reported as pending (one "Not yet sampled" issue, one SNS message) and
the next day's run picks it up. The section below still applies to a
manifest that lands after Friday's run, or to a dispatch you want now.

This is not hypothetical and it is easy to miss: 2026-W33 sampled
successfully at 16:31 UTC after capacity retries pushed the start to
16:04, three hours after the publish (then at 13:00 UTC) had already 404'd and filed
its issue. The manifest sat unpublished for eight days while the failure
looked identical to a week that produced no data at all.

Before assuming a red publish means a lost week, check whether the data
exists:

```bash
aws s3 ls s3://meridian-archive-prod/meridian/manifests/ --region us-east-2 | tail -5
```

If the week's manifest is there, nothing needs re-sampling. Publish it:

```bash
gh workflow run weekly-pipeline.yml --ref main -f week=<ISO week>
```

The `health` job may still go red on a data-quality finding. That is by
design and does not block the site: the site build gates on the
`publish` job's `artifacts_committed` output, not on the workflow's
conclusion.

## Late window

The rule (methodology `#late-runs`, `meridian/sampling/weeks.py`): a
week whose scheduled run fails for an operational reason may still be
sampled, or completed, up to **72 hours** after its slot (Monday 04:00
America/Chicago, so the cutoff is Thursday 04:00 local, 10:00 UTC in
winter and 09:00 UTC in summer). After that the week is closed.

What happens on its own:

| When | What | Where |
| --- | --- | --- |
| Mon 04:00 local | Scheduled run, 3 attempts in ~15 min | `meridian-orchestrator` |
| Every 3 h, Mon 06:30 to Thu 03:30 local | Late retry: starts a run only if the week has no manifest in S3, the instance is stopped, and fewer than 3 runs were dispatched for the week | `meridian-late-retry` (`late_retry.tf`) |
| Mon to Fri 18:00 UTC | Publish. Missing manifest inside the window or 12 h after it: "pending", one issue and one SNS. Missing after that: fail, "publish failed" issue | `weekly-pipeline.yml` |
| Every site build | Any sample from a run that began > 1 h after the slot puts a "Captured late" banner on the week's pages and README | `site/src/data_coverage.py` |

What needs a person:

- **An empty provider balance or a broken credential.** The late retry
  only restarts runs that produced no manifest. A run that sampled some
  models and lost others to billing (2026-W36, W45) published a
  manifest, so nothing retries it. Top up or fix the credential, then
  complete the week by hand before the cutoff:

  ```bash
  # SSM session or send-command on the instance, after starting it:
  sudo -u meridian env WEEK=<label> WE_OWN_LIFECYCLE=1 SNS_TOPIC_ARN=<topic> \
      /data/meridian/repo/scripts/run-weekly.sh
  ```

  Then publish it: `gh workflow run weekly-pipeline.yml --ref main -f
  week=<label>`. The scheduled publish runs skip a week already on main,
  so a top-up always needs this dispatch.
- **The dispatch cap.** Three dispatches for a week without a manifest
  means the run keeps dying for a reason a retry will not fix. The late
  retry logs `dispatch_cap` and stops. Read
  `/data/meridian/logs/run-weekly.log`, fix the cause, and run by hand
  inside the window.

Disclosure is automatic. The "Captured late" banner is computed from the
run log on every build, so a late run needs no ledger entry. A `note`
line in `data/gaps.jsonl` is still welcome when the reason is worth
stating (2026-W45's is the model).

Never start a late run because of what a week's results look like. The
rule's defence against cherry-picking is that only an operational
failure, recorded before any data exists, ever triggers one.

## Replacing the root volume (OS upgrade)

The instance's operating system comes from its AMI. To move to a newer
one (Ubuntu 22.04 to 24.04 in 2026-12), replace the root volume in place
with EC2's replace-root-volume task instead of building a new instance.
The task keeps the instance ID, its network address, the instance
profile and both data volumes, so nothing in Terraform or the Lambdas
changes. Only the root volume is new.

What meridian keeps on the root volume, and the bootstrap recreates: the
`/etc/fstab` line for `/data/meridian`, the `meridian` and `ollama`
users, the system ollama (0.23.1) and its unit, the `ollama-pinned` unit,
`uv`, and `/etc/meridian/config.env`. Until 2026-12 the repo's `.venv`
also pointed at the AMI's `/usr/local/bin/python3.12`, so replacing the
root broke it; the rebuild below moves it to a uv-managed Python under
`/data/meridian/.local/share/uv/python`. Everything else (the repo, both
model stores, the pinned engine) is on the meridian data volume and is
not touched.

Specter's user data re-runs on the new root's first boot. It finds
specter's volume by its EBS volume ID, so it cannot mount meridian's
volume at `/data` (it picked `/dev/nvme2n1` before 2026-12, which is not
stable on this instance). Check that before going further.

The order, using the `ssm` helper from the W34 recovery above (any
comment but the orchestrator's keeps the reaper away):

1. **Before.** Start the instance and arm the backstop. As root, save to
   `/data/meridian/maint/<date>/`: `id meridian`, `id ollama`,
   `/etc/meridian/config.env`, `/etc/fstab`, `uname -r`, `nvidia-smi`,
   both engines' `--version`, `ollama list` on `:11434` and `:11435`, and
   sha256 sums of `/usr/local/bin/ollama` and every file under
   `/usr/local/lib/ollama`. Copy those two paths there as well: they are
   the exact control engine, restorable byte for byte. Copy
   `/usr/local/bin/uv` and `uvx` too, and a tarball of
   `/etc/systemd/system`.
2. **Fingerprint.** Bring the checkout to `origin/main` the way the
   wrapper does (`git fetch`, `git reset --hard origin/main`, then
   `uv sync --frozen --group analysis-heavy --group changepoint`; a plain
   `uv sync` removes those groups). Give `meridian` a folder
   (`install -d -o meridian -g meridian /data/meridian/maint/<date>/fingerprint`),
   then as meridian, from the repo:
   `uv run python scripts/env_fingerprint.py capture --out /data/meridian/maint/<date>/fingerprint/before.json`.
   Every corpus prompt, both local models, temperature 0, twice each,
   about 15 minutes.
3. **Snapshots** of the root volume and the meridian data volume.
4. **Replace.** The task needs an AMI whose snapshot this account can
   read. Amazon's Deep Learning AMIs fail with
   `InvalidSnapshot.NotFound`, and `copy-image` refuses them too, so make
   an AMI of our own first: launch a `t3.medium` from the public AMI in
   the instance's subnet and security group, with
   `--instance-initiated-shutdown-behavior stop` and user data that waits
   for cloud-init, runs `cloud-init clean --logs --machine-id` and powers
   off (`systemd-run --on-active=30 /bin/bash -c 'cloud-init status
   --wait; cloud-init clean --logs --machine-id; sync; systemctl
   poweroff'`). When it has stopped, `aws ec2 create-image` from it,
   wait for `available`, check its `BootMode` (`uefi-preferred`) and
   `PlatformDetails` match the current AMI, and terminate the builder.
   Then `aws ec2 create-replace-root-volume-task --instance-id
   i-09453a7a969ca4ea5 --image-id <own ami> --no-delete-replaced-root-volume`
   and poll `describe-replace-root-volume-tasks` until `succeeded` (30 s
   in 2026-12). A snapshot will not do: the task only takes snapshots
   of the instance's own root volumes. The instance reboots, which
   cancels the backstop: arm it again once SSM answers.
5. **Check the mounts.** `findmnt /data` must be specter's volume
   (`lsblk -dno NAME,SERIAL` shows `vol02fb4ee2da4baf41f` on it), and
   `/var/log/specter-bootstrap.log` must show it found the volume.
   `/var/lib/cloud/instances/` should list only this instance.
6. **Rebuild.** As root: `mkdir -p /data/meridian && mount
   LABEL=meridian-data /data/meridian`. Put the saved `uv` binaries back
   in `/usr/local/bin` first (step 1 copies them), or the bootstrap
   installs the latest `uv`. Check whether step 1's IDs are free
   (`getent passwd <uid>`, `getent group <gid>`): on Ubuntu 24.04, 996 is
   `systemd-timesync` and group 997 is `crontab`, so the 22.04 IDs could
   not be reused. Run `/data/meridian/repo/scripts/ec2-bootstrap.sh` with
   `MERIDIAN_VOLUME_ID=vol-08d8823e42d26e038`, plus
   `MERIDIAN_UID`/`MERIDIAN_GID`/`OLLAMA_UID`/`OLLAMA_GID` only where
   they are free; otherwise the users get new IDs and the bootstrap
   re-owns the volume. Compare the new ollama's sha256 sums with step 1;
   if any differs, stop ollama, restore the saved files and compare
   again. `ollama list` on both ports must match step 1 digest for
   digest. Then, as meridian, rebuild the venv on a uv-managed Python,
   which lives on the data volume and survives the next replacement:
   `uv python install 3.12.10` and `uv sync --frozen --python 3.12.10
   --group analysis-heavy --group changepoint`. Put `config.env` back.
7. **Fingerprint again** to `fingerprint/after.json`, then
   `uv run python scripts/env_fingerprint.py compare fingerprint/before.json fingerprint/after.json`.
   `identical` (exit 0) means the control group did not notice the
   change. `changed` (exit 1) is a step in the noise floor: the
   methodology page names the first week on the new OS and what moved.
   `inconclusive` (exit 2) means temperature 0 was not reproducible or
   the two captures did not run the same thing; read the report.
8. **Rehearsal**, then stop the instance. Keep the old root volume and
   the snapshots until the first week on the new OS has published, then
   delete them.

Rollback, any time after step 4: stop the instance, detach the new root
volume, attach the old one (the task's `OriginalRootVolumeId`) as
`/dev/sda1`, start. The data volumes never changed.

Disclose the change whatever the fingerprint says: the first week on the
new OS, with kernel and driver versions before and after.

## Anthropic federation

Meridian reaches Anthropic without an API key. The instance role and
the provider probe's role each ask AWS STS for a signed identity token
(`GetWebIdentityToken`, audience `https://api.anthropic.com`), and
Anthropic exchanges it for an access token that lasts minutes
(`meridian/anthropic_auth.py`; the probe does the same in
`lambda/provider_probe.py`). OpenAI still uses its SSM key.

One-time setup, by the owner:

1. AWS, once per account: turn on IAM's "Outbound web identity
   federation" (IAM, Account settings, or
   `aws iam enable-outbound-web-identity-federation`) and note the issuer
   URL (`aws iam get-outbound-web-identity-federation-info`), of the form
   `https://<uuid>.tokens.sts.global.api.aws`.
2. Claude Console, Workload identity, Connect workload, AWS: register
   that issuer (discovery), create a service account in the workspace
   the API key used, and two rules, each with `subject_prefix` set to one
   exact role ARN (specter's instance role, and
   `meridian-provider-probe`), audience `https://api.anthropic.com`,
   scope `workspace:developer` (the only workspace scope the Console
   offers; the SDK sends no scope, the server takes it from the rule).
   Note the organization ID, both rule IDs, the service account ID and
   the workspace ID.
3. `terraform.tfvars`: `anthropic_federation = { organization_id = ...,
   workspace_id = ..., service_account_id = ..., probe_rule_id = ... }`,
   then plan and apply. The probe switches to federation; the instance
   role gets `sts:GetWebIdentityToken`.
4. `/etc/meridian/config.env` on the instance: delete
   `MERIDIAN_SECRETS_SSM_ANTHROPIC_PATH` and set
   `ANTHROPIC_FEDERATION_RULE_ID` (the instance's rule),
   `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_SERVICE_ACCOUNT_ID` and
   `ANTHROPIC_WORKSPACE_ID`. Never set `ANTHROPIC_API_KEY` beside them:
   the pipeline refuses to start with both.

Check it, on the instance as meridian with config.env loaded, with one
small request to each Anthropic model still on the roster and to the
stance classifier. The request is sent directly, so any failure raises;
the runner's `prepare()` would log and swallow everything except auth
and billing errors.

```bash
set -a; . /etc/meridian/config.env; set +a
.venv/bin/python - <<'PY'
import asyncio
import anthropic
from meridian.anthropic_auth import anthropic_client_auth
from meridian.config import load_config
cfg = load_config()
ids = {r.model_id for r in cfg.runners
       if r.provider == "anthropic" and r.enabled and not r.last_week}
ids.add(cfg.stance.model_id)
async def main():
    client = anthropic.AsyncAnthropic(**anthropic_client_auth())
    for model in sorted(ids):
        r = await client.messages.create(model=model, max_tokens=16,
            messages=[{"role": "user", "content": "Reply with the word ok."}])
        print(model, r.stop_reason, "".join(getattr(b, "text", "") for b in r.content))
asyncio.run(main())
PY
```

Then invoke the probe by hand ("Provider probe" above). Every Anthropic
target must come back OK.

When it fails, the token endpoint's 401 is deliberately opaque
("Authentication failed"). The reason is in the Console's Workload
identity page, authentication history. The usual causes: the rule's
`subject_prefix` is not the exact role ARN, the rule ID belongs to the
other role (on 2026-12-05 the two were swapped at first: the rule IDs
do not say whose they are, so test each from where it is used), the
audience differs, or the account setting in step 1 is off (STS then refuses with
`OutboundWebIdentityFederationDisabledException`, which the probe pages
as AUTH). A refused exchange halts that runner for the week, the same
as a revoked key.

Rolling back while the key still exists: put
`MERIDIAN_SECRETS_SSM_ANTHROPIC_PATH` back in config.env, remove the
four federation lines, and set `anthropic_federation = null`.

Retiring the key, after a clean Anthropic week on federation: delete it
in the Console, then remove `/meridian/anthropic-api-key`, its outputs
and variables from Terraform, and the probe's `ANTHROPIC_KEY_PARAM`.
