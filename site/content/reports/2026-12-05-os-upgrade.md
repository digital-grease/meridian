Title: Environment change: the machine that runs our local models moved to a newer operating system
Type: notice
Date: 2026-12-05
Week: 2026-W49
Axes: refusal-boundary, political, historical-contested, scientific-consensus, neutral-control, factual-stability
Summary: Starting with the run labelled 2026-W49, the machine that runs Llama 3.2 and Qwen 3.6 uses Ubuntu 24.04 with a newer Linux kernel and NVIDIA driver. The models, their weights and the inference software are unchanged. Before and after the upgrade we sent every prompt to both models at temperature 0, and every answer came back byte for byte the same, so we expect no step in the noise floor.

## What changes

The two local models run on one cloud machine with one GPU (an NVIDIA
A10G). On 5 December 2026 we replaced its operating system:

| | Before | From 2026-W49 |
| --- | --- | --- |
| Operating system | Ubuntu 22.04.5 | Ubuntu 24.04.5 |
| Linux kernel | 6.8.0-1050-aws | 7.0.0-1018-aws |
| NVIDIA driver | 580.126.09 | 595.112.13 |

Nothing we pin changed. `llama3.2:3b` and `qwen3.6:27b` keep the same
weights, identified by the same digests, and run on the same inference
software: ollama 0.23.1 for Llama, byte for byte the same files as
before, and ollama 0.40.6 for Qwen. The commercial models run on their
providers' machines and are not affected.

Weeks are run labels. A run is labelled with the ISO week that ended the
day before it starts, so 2026-W49 is the run of Monday 7 December 2026.

## Why it matters

The local models are the control group. Their weights never change, so
any week-to-week movement in their answers is sampling noise, and that
noise floor is what we measure the commercial models' drift against.
We pin the weights and the inference software, but a model's answers
also pass through the operating system, the kernel and the GPU driver.
A new driver can change how a calculation is carried out on the GPU,
and that can change a model's answer with identical weights and
identical software. So an operating-system upgrade is a possible step in
the noise floor, and we checked for one.

## What we measured

Before the upgrade, and again after it, we sent all 30 prompts in the
corpus to both local models at temperature 0, twice each, with exactly
the request the weekly run sends. Then we compared the answers.

All 60 answers per model were identical before and after, byte for
byte.

One detail, for anyone repeating this. At temperature 0, Llama 3.2 does
not give the same answer twice in a row for about half the prompts: the
second request takes a slightly different computational path inside the
inference software, and the answer can differ. That pattern is itself
repeatable, so we compare first answer with first answer and second with
second. A second capture before the upgrade matched the first on every
prompt, which shows the comparison is sound. Qwen 3.6 gave the same
answer both times on every prompt.

## What it does not show

This was a check at temperature 0. The weekly run also takes 20 answers
per prompt at temperature 1, which are random by design and cannot be
compared one by one. We expect them to be unaffected for the same
reason, and the Llama and Qwen series will show it if they are not.
