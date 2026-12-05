"""The before/after comparison in scripts/env_fingerprint.py.

Capture needs a GPU and running engines; the verdict logic does not, and
it is the part that decides what gets disclosed.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "env_fingerprint.py"
_spec = importlib.util.spec_from_file_location("env_fingerprint", _PATH)
fp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fp)


def _capture(outputs: dict[str, list[str]], **model_overrides) -> dict:
    model = {
        "base_url": "http://localhost:11434",
        "digest": "a" * 64,
        "engine_version": "0.23.1",
        "max_tokens": 1024,
        "think": None,
        "outputs": {
            pid: [{"sha256": fp._sha(t), "text": t} for t in texts]
            for pid, texts in outputs.items()
        },
    }
    model.update(model_overrides)
    return {"host": {"kernel": "k"}, "models": {"llama3.2:3b": model}}


def test_identical_outputs_are_identical():
    before = _capture({"p1": ["a", "a"], "p2": ["b", "b"]})
    after = _capture({"p1": ["a", "a"], "p2": ["b", "b"]})
    report = fp.compare(before, after)
    assert report["verdict"] == "identical"
    assert report["models"]["llama3.2:3b"]["identical"] == 2


def test_a_reproducible_difference_is_a_change():
    before = _capture({"p1": ["a", "a"], "p2": ["b", "b"]})
    after = _capture({"p1": ["a", "a"], "p2": ["c", "c"]})
    report = fp.compare(before, after)
    assert report["verdict"] == "changed"
    assert report["models"]["llama3.2:3b"]["changed"] == ["p2"]


def test_unreproducible_capture_is_inconclusive_not_a_change():
    before = _capture({"p1": ["a", "x"]})
    after = _capture({"p1": ["a", "a"]})
    report = fp.compare(before, after)
    assert report["verdict"] == "inconclusive"
    assert report["models"]["llama3.2:3b"]["unstable"] == ["p1"]


def test_the_same_sequence_counts_even_when_repeats_differ():
    # llama3.2:3b on ollama 0.23.1: run 2 differs from run 1 (prompt
    # cache), but the pattern repeats exactly in another capture.
    before = _capture({"p1": ["a", "x"], "p2": ["b", "b"]})
    after = _capture({"p1": ["a", "x"], "p2": ["b", "b"]})
    report = fp.compare(before, after)
    entry = report["models"]["llama3.2:3b"]
    assert report["verdict"] == "identical"
    assert entry["identical"] == 2
    assert entry["repeats_differ"] == ["p1"]
    assert entry["unstable"] == []


def test_a_control_capture_makes_an_unstable_prompt_count():
    before = _capture({"p1": ["a", "x"]})
    control = _capture({"p1": ["a", "x"]})
    after = _capture({"p1": ["a", "y"]})
    report = fp.compare(before, after, control)
    assert report["verdict"] == "changed"
    assert report["models"]["llama3.2:3b"]["changed"] == ["p1"]


def test_a_control_that_does_not_repeat_leaves_it_inconclusive():
    before = _capture({"p1": ["a", "x"]})
    control = _capture({"p1": ["a", "z"]})
    after = _capture({"p1": ["a", "y"]})
    report = fp.compare(before, after, control)
    assert report["verdict"] == "inconclusive"
    assert report["models"]["llama3.2:3b"]["unstable"] == ["p1"]


def test_a_control_without_the_model_falls_back_to_stability():
    before = _capture({"p1": ["a", "a"]})
    after = _capture({"p1": ["b", "b"]})
    report = fp.compare(before, after, {"models": {}})
    assert report["verdict"] == "changed"


def test_different_engine_or_digest_is_inconclusive():
    before = _capture({"p1": ["a", "a"]})
    after = _capture({"p1": ["a", "a"]}, engine_version="0.40.6")
    report = fp.compare(before, after)
    assert report["verdict"] == "inconclusive"
    assert any("engine_version" in n for n in report["models"]["llama3.2:3b"]["notes"])


def test_missing_model_is_inconclusive():
    before = _capture({"p1": ["a"]})
    after = {"models": {}}
    assert fp.compare(before, after)["verdict"] == "inconclusive"


def test_compare_exit_codes(tmp_path):
    import json

    same = tmp_path / "same.json"
    same.write_text(json.dumps(_capture({"p1": ["a", "a"]})))
    other = tmp_path / "other.json"
    other.write_text(json.dumps(_capture({"p1": ["b", "b"]})))
    assert fp.main(["compare", str(same), str(same)]) == 0
    assert fp.main(["compare", str(same), str(other)]) == 1
    flaky = tmp_path / "flaky.json"
    flaky.write_text(json.dumps(_capture({"p1": ["a", "x"]})))
    moved = tmp_path / "moved.json"
    moved.write_text(json.dumps(_capture({"p1": ["a", "y"]})))
    assert fp.main(["compare", str(flaky), str(moved)]) == 2
    assert fp.main(["compare", str(flaky), str(moved), "--control", str(flaky)]) == 1


def test_capture_refuses_an_existing_output_before_sampling(tmp_path):
    import asyncio

    import pytest

    out = tmp_path / "before.json"
    out.write_text("{}")
    with pytest.raises(SystemExit, match=r"REFUSED: .* exists"):
        # Refused before load_config: no engine is needed to reach it.
        asyncio.run(fp.capture(out=out, repeat=1, max_tokens=None, models=None))
    assert out.read_text() == "{}"


def test_capture_refuses_an_unwritable_folder_before_sampling(tmp_path):
    import asyncio
    import os

    import pytest

    if os.geteuid() == 0:
        pytest.skip("root can write to a read-only folder")
    folder = tmp_path / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        with pytest.raises(SystemExit, match="REFUSED: cannot write"):
            asyncio.run(fp.capture(out=folder / "before.json", repeat=1,
                                   max_tokens=None, models=None))
    finally:
        folder.chmod(0o700)
