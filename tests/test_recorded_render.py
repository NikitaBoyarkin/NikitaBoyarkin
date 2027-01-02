"""The whole render, replayed from a recording — no token, no network.

The builders are unit-tested individually; this is the only check that the
*pipeline* (fetch shape → every card → outline → budget → GEO files) still runs
when GitHub is not reachable, which is exactly the situation on a pull request
from a fork. It is the local answer to "can I reproduce the profile?".
"""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
FIXTURE = ROOT / "fixtures" / "inputs.json"

sys.path.insert(0, str(SCRIPTS))

import build_profile as bp  # noqa: E402

EXPECTED = {
    *bp.card_filenames(),
    bp.LLMS_TXT_NAME,
    bp.PROFILE_JSON_NAME,
}


def _render(out_dir: Path) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin"}
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "build_profile.py"),
            "--data",
            str(FIXTURE),
            "--out",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


@pytest.fixture(scope="module")
def rendered(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("recorded")
    result = _render(out)
    assert result.returncode == 0, result.stderr
    return out


def test_recorded_render_needs_no_token(rendered):
    names = {path.name for path in rendered.iterdir()}
    assert names == EXPECTED


def test_recorded_render_is_deterministic(tmp_path, rendered):
    again = tmp_path / "again"
    result = _render(again)
    assert result.returncode == 0, result.stderr
    for name in EXPECTED:
        first = (rendered / name).read_text(encoding="utf-8")
        second = (again / name).read_text(encoding="utf-8")
        # "Last updated" is the one line that is meant to move; nothing else may.
        assert bp._without_timestamp(first) == bp._without_timestamp(second), name


def test_recorded_cards_are_outlined_and_within_budget(rendered):
    for name in bp.card_filenames():
        body = (rendered / name).read_text(encoding="utf-8")
        assert "<text" not in body, f"{name} still renders text in the reader's font"
        assert "id='card-text'" in body, f"{name} lost its string twin"
        budget = bp.ASSET_BUDGET_BYTES.get(name)
        if budget:
            assert len(body.encode()) <= budget, f"{name} is over its {budget} B budget"


def test_recorded_render_says_what_it_reads(rendered, tmp_path):
    result = _render(tmp_path / "chatty")
    assert "no network, no token" in result.stdout
    assert "README left untouched" in result.stdout


def test_data_without_out_is_refused(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "build_profile.py"), "--data", str(FIXTURE)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode != 0
    assert "--data needs --out" in result.stderr
