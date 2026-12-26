"""Check the first-run experience from a checkout without Git LFS."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("command", ["reproduce", "audit", "backtest"])
def test_unmaterialized_orderbook_explains_how_to_fetch_it(tmp_path, command):
    target = tmp_path / "orderbook" / "2026-03-19.parquet"
    target.parent.mkdir()
    target.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 4200\n")
    output = tmp_path / "results"
    result = subprocess.run(
        [
            sys.executable, "-m", "market_maker.cli", command,
            "--suite-size", "smoke", "--data-dir", str(tmp_path), "--output-dir", str(output),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert target.name in result.stderr
    assert "git lfs pull" in result.stderr
    assert "Traceback" not in result.stderr
    assert not list(output.glob("**/*.csv"))
