from pathlib import Path

import pytest


def test_sealed_profile_trace_is_retained_only_under_provenance(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from m2_hf_artifacts import scoped_files

    trace = "provenance/paired38-combination-tests/trace/rank-0.trace.json.gz"
    artifact = tmp_path / trace
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"sealed trace")
    assert scoped_files(tmp_path, [trace]) == {trace: artifact}

    for invalid in ("logs/rank-0.trace.json.gz", "provenance/arbitrary.tar.gz"):
        with pytest.raises(ValueError, match="unexpected artifact type"):
            scoped_files(tmp_path, [invalid])
