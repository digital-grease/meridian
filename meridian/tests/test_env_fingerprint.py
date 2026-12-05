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
