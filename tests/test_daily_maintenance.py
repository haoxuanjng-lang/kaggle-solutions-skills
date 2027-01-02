# Copyright (c) 2026 haoxuanjng-lang. SPDX-License-Identifier: MIT
import importlib.util
import io
from http.client import IncompleteRead
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("daily_maintenance", ROOT / "scripts" / "daily_maintenance.py")
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)


class DailyMaintenance(unittest.TestCase):
    def test_failure_does_not_hide_other_checks_or_generate_missing_plan_validation(self):
        calls = []

        def run(name, command):
            calls.append((name, command))
            return {"name": name, "ok": name not in ("python-behavior", "scenario-plan:rogii"), "returncode": 1}

        report = daily.maintenance(run=run, observe=lambda: [], retrieve=lambda: [])
        self.assertFalse(report["ok"])
        self.assertIn("npm-installer", [name for name, _ in calls])
        self.assertIn("scenario-validate:m5", [name for name, _ in calls])
        self.assertNotIn("scenario-validate:rogii", [name for name, _ in calls])
        blocked = next(check for check in report["checks"] if check["name"] == "scenario-validate:rogii")
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["skipped"])
        output_index = next(command for name, command in calls if name == "scenario-plan:otto").index("--output") + 1
        directory = Path(next(command for name, command in calls if name == "scenario-plan:otto")[output_index]).parent
        self.assertFalse(directory.exists(), "Generated smoke artifacts must be removed")

    def test_nonzero_and_timeout_are_failures(self):
        completed = subprocess.CompletedProcess(["tool"], 2, "", "")
        self.assertFalse(daily.run_check("bad", ["tool"], runner=lambda *args, **kwargs: completed)["ok"])

        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("tool", 1, output="secret-not-for-report")

        report = daily.run_check("timeout", ["tool"], runner=timeout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "timeout")
        self.assertNotIn("secret-not-for-report", json.dumps(report))

    def test_registry_observations_are_informational_and_include_prerelease_tags(self):
        responses = iter([
            io.BytesIO(b'{"latest":"0.2.0-rc.2","next":"0.2.1-alpha.1"}'),
            io.BytesIO(b'{"latest":"4.1.0"}'),
        ])
        observed = daily.observe_harness_versions(opener=lambda request, timeout: next(responses))
        self.assertEqual([item["status"] for item in observed], ["same", "different"])
        self.assertEqual(observed[0]["dist_tags"]["next"], "0.2.1-alpha.1")

        report = daily.maintenance(run=lambda name, command: dict(name=name, ok=True),
                                   observe=lambda: observed, retrieve=lambda: [])
        self.assertEqual(report['harness_versions'][0]['pinned'], '0.2.0-rc.2')
        self.assertIn('| Package | Pinned |', daily.render_summary(report))

    def test_retrieval_distinguishes_known_target_misses_from_failed_searches(self):
        scenarios = json.loads((daily.SKILL / "assets/scenarios.json").read_text(encoding="utf-8"))
        calls = iter(scenarios)

        def search(command, **kwargs):
            scenario = next(calls)
            self.assertEqual(command[2:], ["search", scenario["research_question"], "--limit", "5", "--json"])
            if scenario["id"] == "rogii":
                raise subprocess.TimeoutExpired(command, 30, output="private")
            results = [{"slug": "other"}] * 4
            if scenario["id"] != "amex":
                results.append({"slug": scenario["competition"]})
            output = json.dumps({"archive": {"upstream_commit": "abc"}, "results": results})
            return subprocess.CompletedProcess(command, 0, output)

        items = daily.observe_retrieval(runner=search)
        report = daily.maintenance(run=lambda name, command: dict(name=name, ok=True),
                                   observe=lambda: [], retrieve=lambda: items)
        self.assertTrue(report["ok"])
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(items[-1]["upstream_commit"], "abc")
        summary = daily.render_summary(report)
        self.assertIn("| rogii | unknown |", summary)
        self.assertIn("| amex | miss |", summary)
        self.assertIn("| m5 | 5 |", summary)

    def test_broken_catalog_or_search_output_keeps_retrieval_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scenarios.json"
            for content in (None, "{", '[{"id":"otto"}]'):
                if content:
                    path.write_text(content, encoding="utf-8")
                items = daily.observe_retrieval(catalog=path, runner=lambda *a, **kw: self.fail())
                self.assertEqual([item["status"] for item in items], ["unknown"] * len(daily.SCENARIOS))

        for results in ({}, [{"slug": None}]):
            output = json.dumps({"archive": {"upstream_commit": "abc"}, "results": results})
            items = daily.observe_retrieval(runner=lambda *a, **kw: subprocess.CompletedProcess([], 0, output))
            self.assertTrue(all(item["status"] == "unknown" for item in items))

    def test_registry_failure_and_malformed_metadata_are_unknown(self):
        def failure(request, timeout):
            raise OSError("private network details")

        observed = daily.observe_harness_versions(opener=failure)
        self.assertTrue(all(item["status"] == "unknown" for item in observed))
        self.assertNotIn("private network details", json.dumps(observed))
        malformed = daily.observe_harness_versions(opener=lambda request, timeout: io.BytesIO(b'{"latest":"|bad|"}'))
        self.assertTrue(all(item["status"] == "unknown" for item in malformed))

    def test_truncated_or_deeply_nested_registry_response_is_unknown(self):
        class Truncated(io.BytesIO):
            def read(self, *args):
                raise IncompleteRead(b"partial")

        truncated = daily.observe_harness_versions(opener=lambda request, timeout: Truncated())
        self.assertTrue(all(item["status"] == "unknown" for item in truncated))
        deep_json = b"[" * 2000 + b"0" + b"]" * 2000
        nested = daily.observe_harness_versions(opener=lambda request, timeout: io.BytesIO(deep_json))
        self.assertTrue(all(item["status"] == "unknown" for item in nested))

    def test_pinned_registry_versions_match_both_runtime_workflows(self):
        for workflow in ("daily-maintenance.yml", "ci.yml"):
            content = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8")
            for package, version in daily.HARNESS_PACKAGES.items():
                self.assertIn(f"{package}@{version}", content, workflow)

    def test_summary_is_retained_after_failed_check_and_appends_to_job_summary(self):
        report = {"ok": False, "scope": "No scored competition run", "upstream_review": "Review only",
                  "checks": [{"name": "example", "ok": False, "returncode": 1}]}
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            summary = directory / "job.md"
            summary.write_text("Existing summary\n", encoding="utf-8")
            daily.write_report(report, directory / "report", github_summary=summary)
            self.assertEqual(json.loads((directory / "report/report.json").read_text()), report)
            self.assertIn("Result: **failed**", (directory / "report/summary.md").read_text())
            self.assertTrue(summary.read_text().startswith("Existing summary\n"))


if __name__ == "__main__":
    unittest.main()
