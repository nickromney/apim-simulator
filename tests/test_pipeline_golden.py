"""Keep a plain proxied call byte-equivalent on both sides of the gateway.

The fixture records, for a corpus of calls, the request the backend received
and the reply the caller got: raw header lists in order, bodies by hash, and
the monitoring record. Regenerate it only for an intended behaviour change:
``uv run --extra dev python -m scripts.golden_pipeline_outputs --output
tests/fixtures/performance/pipeline_outputs.json``.
"""

import sys
from pathlib import Path

from scripts.golden_pipeline_outputs import main as pipeline_outputs


def test_pipeline_golden_outputs(tmp_path, monkeypatch) -> None:
    output = tmp_path / "pipeline_outputs.json"
    monkeypatch.setattr(sys, "argv", ["golden_pipeline_outputs", "--output", str(output)])
    pipeline_outputs()
    assert output.read_bytes() == Path("tests/fixtures/performance/pipeline_outputs.json").read_bytes()
