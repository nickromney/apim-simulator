"""Keep calls beyond a plain proxied one byte-equivalent: cache hits, preflights, short circuits, quotas, keys.

The fixture was generated from the source before the round-2 request-path
changes. Some steps edit the live configuration or the environment between
calls, so a per-configuration plan that misses an edit changes an answer here.
Regenerate it only for an intended behaviour change:
``uv run --extra dev python -m scripts.golden_pipeline_extended --output
tests/fixtures/performance/pipeline_outputs_extended.json``.
"""

import sys
from pathlib import Path

from scripts.golden_pipeline_extended import main as extended_outputs


def test_pipeline_extended_golden_outputs(tmp_path, monkeypatch) -> None:
    output = tmp_path / "pipeline_outputs_extended.json"
    monkeypatch.setattr(sys, "argv", ["golden_pipeline_extended", "--output", str(output)])
    extended_outputs()
    assert output.read_bytes() == Path("tests/fixtures/performance/pipeline_outputs_extended.json").read_bytes()
