"""Unit tests for scripts/shift_left_check.py AST discovery, diff hygiene, and frontend gates."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

from scripts import shift_left_check as slc


def test_reverse_import_discovers_indirect_suites():
    """Editing core modules discovers tests that import or mock-patch them directly."""
    impacted_agent = dict(slc.get_affected_test_suites(set(), ["agent/multi_agent.py"]))
    assert any(p == "tests/test_risk_debate.py" for p in impacted_agent.values())

    impacted_tourn = dict(slc.get_affected_test_suites(set(), ["engine/detector_tournament.py"]))
    assert any(
        p == "tests/test_p10_segmented_benchmark_and_horizon.py" for p in impacted_tourn.values()
    )

    impacted_opt = dict(slc.get_affected_test_suites(set(), ["market/options.py"]))
    assert any(p == "tests/test_multi_asset_alerts.py" for p in impacted_opt.values())


def test_diff_hygiene_flags_naive_datetime_now_and_allows_aware():
    """Diff TZ hygiene rejects newly added naive datetime.now()/utcnow() while allowing tz-aware."""
    bad_diff = (
        "+++ b/tests/test_sample.py\n"
        "@@ -10,0 +11,2 @@\n"
        "+    created_at = datetime." + 'now().strftime("%Y-%m-%d %H:%M:%S IST")\n'
        "+    legacy = datetime." + "utcnow()\n"
    )
    with patch.object(
        slc.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, stdout=bad_diff, stderr=""),
    ):
        ok, violations = slc.check_changed_diff_hygiene(
            ["tests/test_sample.py"], diff_scope="cached"
        )
    assert ok is False
    assert len(violations) == 2

    good_diff = (
        "+++ b/tests/test_sample.py\n"
        "@@ -10,0 +11,3 @@\n"
        "+    created_at = datetime." + 'now(IST).strftime("%Y-%m-%d %H:%M:%S IST")\n'
        "+    utc_ts = datetime." + "now(timezone.utc)\n"
        '+    msg = "Avoid naive datetime.' + 'now() in tests"\n'
    )
    with patch.object(
        slc.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, stdout=good_diff, stderr=""),
    ):
        ok_clean, violations_clean = slc.check_changed_diff_hygiene(
            ["tests/test_sample.py"], diff_scope="cached"
        )
    assert ok_clean is True
    assert violations_clean == []


def test_frontend_gate_runs_only_when_macos_app_changes(tmp_path):
    """Frontend hooks/typecheck/vitest trigger strictly when macos-app/ files are touched."""
    assert slc.check_frontend_if_changed(["engine/auto_alert_engine.py"]) == []

    fe_dir = tmp_path / "macos-app"
    (fe_dir / "node_modules").mkdir(parents=True)
    (fe_dir / "package.json").write_text("{}", encoding="utf-8")

    calls: list[list[str]] = []

    def _fake_run_command(title, cmd_args, **kwargs):
        calls.append(cmd_args)
        return True, 0.2, "ok"

    with (
        patch.object(slc, "ROOT_DIR", tmp_path),
        patch.object(slc.shutil, "which", return_value="npm.cmd"),
        patch.object(slc, "run_command", side_effect=_fake_run_command),
    ):
        res = slc.check_frontend_if_changed(["macos-app/src/renderer/src/App.jsx"])
    assert len(res) == 3
    assert all(ok for _, ok, _ in res)
    assert [c[-1] for c in calls] == ["lint:hooks", "typecheck", "test"]
