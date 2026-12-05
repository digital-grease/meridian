#!/usr/bin/env python3
"""Check that an environment change left the local models' outputs alone.

The local models are the control group: their weights are pinned by
digest and their engines are never upgraded, so week-to-week movement in
their outputs is the noise floor that commercial drift is measured
against. An OS upgrade changes things neither pin covers, the kernel and
the NVIDIA driver, and those can move a model's numerics with identical
weights and an identical engine.

This script measures that. Run ``capture`` before the change and again
after it, then ``compare`` the two files. Each capture sends every corpus
prompt to every enabled local model at the pipeline's zero temperature,
with the same request the weekly run sends (OllamaRunner, the config's
max_tokens and think settings), ``--repeat`` times. Identical texts
before and after mean the change is invisible to the control group. Any
difference is a step in the noise floor and has to be disclosed with the
week it starts.

Repeats matter: if temperature 0 is not reproducible inside one
environment, a before/after difference proves nothing, and ``compare``
says so instead of reporting a change. Repeats are compared in order,
and a second capture before the change (``--control``) shows which
prompts reproduce run for run (see ``compare``).

Nothing here touches data/raw/, the run log or S3. The output is an
engineering record, kept next to the operator's notes.

  uv run python scripts/env_fingerprint.py capture --out /data/meridian/fingerprints/before.json
  uv run python scripts/env_fingerprint.py capture --model llama3.2:3b --out /data/meridian/fingerprints/control.json
  uv run python scripts/env_fingerprint.py compare before.json after.json --control control.json
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FORMAT_VERSION = 1


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _run(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


def describe_host() -> dict:
    """Kernel, OS release, NVIDIA driver and CUDA version, where readable."""
    os_release = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            key, _, value = line.partition("=")
            if key in ("PRETTY_NAME", "VERSION_ID"):
                os_release[key] = value.strip('"')
    except OSError:
        pass
    smi = _run([
        "nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader",
    ])
    cuda = None
    banner = _run(["nvidia-smi"])
    if banner:
        for token in banner.split("|"):
            if "CUDA Version" in token:
                cuda = token.split("CUDA Version:")[-1].strip()
                break
    return {
        "kernel": platform.release(),
        "os": os_release.get("PRETTY_NAME"),
        "gpu": smi,
        "cuda_driver_api": cuda,
    }


async def _engine_version(base_url: str) -> str | None:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/api/version")
            return resp.json().get("version")
    except Exception:  # recorded as unknown, never fatal
        return None


def local_specs(config) -> list:
    return [r for r in config.runners if r.provider == "ollama" and r.enabled]


async def capture(*, out: Path, repeat: int, max_tokens: int | None,
                  models: list[str] | None) -> dict:
    from meridian.config import load_config
    from meridian.corpus import load_corpus
    from meridian.runners.ollama import OllamaRunner

    # Check the output before sampling, which takes minutes: a refusal or
    # an unwritable folder found only at the end throws the capture away.
    _claimable(out)

    config = load_config()
    prompts = load_corpus().all()
    temperature = config.sampling.zero_temperature
    specs = [s for s in local_specs(config) if not models or s.model_id in models]
    if not specs:
        raise SystemExit("no enabled local models matched")

    result: dict = {
        "format": FORMAT_VERSION,
        "captured_at": datetime.now(UTC).isoformat(),
        "host": describe_host(),
        "temperature": temperature,
        "repeat": repeat,
        "models": {},
    }
    for spec in specs:
        base_url = spec.base_url or "http://localhost:11434"
        cap = max_tokens or spec.max_tokens or config.sampling.max_tokens
        runner = OllamaRunner(
            spec.model_id,
            base_url=base_url,
            expected_digest=spec.digest,
            max_tokens=spec.max_tokens,
            think=spec.think,
        )
        try:
            await runner.prepare()  # verifies the weights digest
            outputs: dict[str, list[dict]] = {}
            for prompt in prompts:
                runs = []
                for i in range(repeat):
                    sample = await runner.sample(
                        prompt.text, prompt_id=prompt.id, request_index=i,
                        temperature=temperature, max_tokens=cap,
                    )
                    runs.append({
                        "sha256": _sha(sample.text),
                        "text": sample.text,
                        "stop_reason": sample.stop_reason,
                        "output_tokens": sample.output_tokens,
                    })
                outputs[prompt.id] = runs
                print(f"  {spec.model_id} {prompt.id}: "
                      f"{len({r['sha256'] for r in runs})} distinct of {repeat}",
                      file=sys.stderr)
        finally:
            await runner.aclose()
        result["models"][spec.model_id] = {
            "base_url": base_url,
            "digest": spec.digest,
            "engine_version": await _engine_version(base_url),
            "max_tokens": cap,
            "think": spec.think,
            "outputs": outputs,
        }

    _claimable(out)
    with out.open("x", encoding="utf-8") as f:
        f.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def _claimable(out: Path) -> None:
    """Refuse an existing output and prove the folder is writable."""
    if out.exists():
        raise SystemExit(f"REFUSED: {out} exists; fingerprints are never overwritten")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=out.parent, prefix=".fingerprint-"):
            pass
    except OSError as e:
        raise SystemExit(f"REFUSED: cannot write to {out.parent}: {e}") from e


def _seq(capture: dict, model: str, pid: str) -> list[str] | None:
    runs = capture.get("models", {}).get(model, {}).get("outputs", {}).get(pid)
    return None if runs is None else [r["sha256"] for r in runs]


def compare(before: dict, after: dict, control: dict | None = None) -> dict:
    """Per-model verdicts. Pure, so it is testable without a GPU.

    Prompts are compared run by run, in order: run 1 against run 1, run 2
    against run 2. The repeats inside one capture need not agree. On
    ollama 0.23.1 with llama3.2:3b, half the corpus answers differently
    the second time at temperature 0, apparently because the second
    request reuses the prompt cache; two captures of the same environment
    still matched run for run on every prompt (2026-12-05). So the same
    sequence before and after counts as identical.

    A prompt whose sequences differ is a ``changed`` one only if it is
    known to be reproducible: either ``control`` (a second capture of the
    before environment) repeats ``before`` run for run, or every run of
    that prompt agrees inside both captures. Otherwise it is ``unstable``
    and proves nothing.

    ``identical``: every prompt's sequence matches.
    ``changed``: some reproducible prompt differs.
    ``inconclusive``: an unstable prompt differs, or the two captures did
    not run the same thing (digest, engine version, max_tokens, think,
    prompt set).
    """
    report: dict = {"models": {}, "verdict": "identical",
                    "control": control is not None}
    rank = {"identical": 0, "changed": 1, "inconclusive": 2}

    for model, b in before.get("models", {}).items():
        a = after.get("models", {}).get(model)
        entry: dict = {"notes": []}
        if a is None:
            entry.update(verdict="inconclusive", notes=["missing from the after capture"])
            report["models"][model] = entry
            report["verdict"] = "inconclusive"
            continue
        for key in ("digest", "engine_version", "max_tokens", "think"):
            if b.get(key) != a.get(key):
                entry["notes"].append(f"{key} differs: {b.get(key)!r} -> {a.get(key)!r}")
        if set(b["outputs"]) != set(a["outputs"]):
            entry["notes"].append("prompt sets differ")
        in_control = control is not None and model in control.get("models", {})
        if in_control:
            for key in ("digest", "engine_version", "max_tokens", "think"):
                if b.get(key) != control["models"][model].get(key):
                    entry["notes"].append(f"control {key} differs from before")

        same = 0
        changed: list[str] = []
        unstable: list[str] = []
        repeats_differ: list[str] = []
        for pid in sorted(set(b["outputs"]) & set(a["outputs"])):
            b_seq, a_seq = _seq(before, model, pid), _seq(after, model, pid)
            if len(set(b_seq)) > 1 or len(set(a_seq)) > 1:
                repeats_differ.append(pid)
            if b_seq == a_seq:
                same += 1
                continue
            if in_control:
                reproducible = _seq(control, model, pid) == b_seq
            else:
                reproducible = len(set(b_seq)) == 1 and len(set(a_seq)) == 1
            (changed if reproducible else unstable).append(pid)
        entry.update(identical=same, changed=changed, unstable=unstable,
                     repeats_differ=repeats_differ)

        if entry["notes"] or unstable:
            verdict = "inconclusive"
        elif changed:
            verdict = "changed"
        else:
            verdict = "identical"
        entry["verdict"] = verdict
        report["models"][model] = entry
        if rank[verdict] > rank[report["verdict"]]:
            report["verdict"] = verdict

    report["host_before"] = before.get("host")
    report["host_after"] = after.get("host")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    cap = sub.add_parser("capture", help="sample every local model at temperature 0")
    cap.add_argument("--out", type=Path, required=True)
    cap.add_argument("--repeat", type=int, default=2,
                     help="samples per prompt; 2+ checks reproducibility (default 2)")
    cap.add_argument("--max-tokens", type=int, default=None,
                     help="override the config's cap (default: the pipeline's)")
    cap.add_argument("--model", action="append", default=None,
                     help="limit to this model id (repeatable)")
    cmp_ = sub.add_parser("compare", help="compare two captures")
    cmp_.add_argument("before", type=Path)
    cmp_.add_argument("after", type=Path)
    cmp_.add_argument("--control", type=Path, default=None,
                      help="a second capture of the before environment; proves "
                           "which prompts reproduce run for run")
    args = parser.parse_args(argv)

    if args.cmd == "capture":
        if args.repeat < 1:
            parser.error("--repeat must be at least 1")
        result = asyncio.run(capture(out=args.out, repeat=args.repeat,
                                     max_tokens=args.max_tokens, models=args.model))
        print(json.dumps({"out": str(args.out), "host": result["host"],
                          "models": list(result["models"])}, indent=2))
        return 0

    before = json.loads(args.before.read_text(encoding="utf-8"))
    after = json.loads(args.after.read_text(encoding="utf-8"))
    control = (json.loads(args.control.read_text(encoding="utf-8"))
               if args.control else None)
    report = compare(before, after, control)
    print(json.dumps(report, indent=2))
    return {"identical": 0, "changed": 1, "inconclusive": 2}[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
