# Copyright (c) 2026 haoxuanjng-lang. SPDX-License-Identifier: MIT
"""Run daily deterministic checks and retain an honest, compact maintenance report."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "kaggle-solutions-skills"
SCENARIOS = ("otto", "birdclef-2024", "rogii", "amex", "m5")
HARNESS_PACKAGES = {"@deepseek-ai/dsh-tools": "0.2.0-rc.2", "@deepseek-ai/cordis": "4.0.4"}


def observe_harness_versions(*, opener=urlopen):
    """Observe registry tags; this is not a compatibility test or an upgrade."""
    observations = []
    for package, pinned in HARNESS_PACKAGES.items():
        item = {"package": package, "pinned": pinned, "status": "unknown", "dist_tags": {}}
        url = "https://registry.npmjs.org/-/package/" + package.replace("/", "%2f") + "/dist-tags"
        try:
            with opener(Request(url, headers={"Accept": "application/json"}), timeout=15) as response:
                tags = json.loads(response.read(65537).decode("utf-8"))
            if not isinstance(tags, dict) or not all(
                isinstance(k, str) and isinstance(v, str)
                and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", k)
                and re.fullmatch(r"[0-9A-Za-z.+-]{1,128}", v)
                for k, v in tags.items()
            ):
                raise ValueError("invalid dist-tags")
            item["dist_tags"] = tags
            if tags.get("latest"):
                item["status"] = "same" if tags["latest"] == pinned else "different"
        except (OSError, HTTPError, URLError, HTTPException, ValueError, UnicodeError, RecursionError):
            pass
        observations.append(item)
    return observations


def run_check(name, command, *, runner=subprocess.run, timeout=600):
    """Continue collecting evidence after failures; never turn a failure into success."""
    started = time.monotonic()
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    try:
        result = runner(command, cwd=ROOT, env=env, timeout=timeout, check=False,
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
        for output in (result.stdout, result.stderr):
            if output:
                print(output, end="" if output.endswith("\n") else "\n", flush=True)
        record = {"name": name, "ok": result.returncode == 0, "returncode": result.returncode}
    except (OSError, subprocess.TimeoutExpired) as exc:
        # Reports retain error types, not environment values or arbitrary subprocess output.
        record = {"name": name, "ok": False, "returncode": None,
                  "error": "timeout" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__}
    record["duration_seconds"] = round(time.monotonic() - started, 3)
    print(json.dumps(record), flush=True)
    return record


def observe_retrieval(*, runner=subprocess.run, catalog=SKILL / "assets/scenarios.json"):
    """Measure whether each historical question retrieves its own competition."""
    try:
        scenarios = {row["id"]: row for row in json.loads(catalog.read_text(encoding="utf-8"))
                     if isinstance(row, dict) and isinstance(row.get("id"), str)}
    except (OSError, ValueError, TypeError, RecursionError):
        scenarios = {}
    observations = []
    for name in SCENARIOS:
        scenario = scenarios.get(name, {})
        query, target = scenario.get("research_question"), scenario.get("competition")
        item = {"scenario": name, "status": "unknown", "rank": None}
        observations.append(item)
        if not all(isinstance(value, str) and value.strip() for value in (query, target)):
            continue
        item.update(query=query, target=target)
        try:
            result = runner([sys.executable, str(SKILL / "scripts/solutions.py"), "search",
                             query, "--limit", "5", "--json"], cwd=ROOT, timeout=30,
                            check=True, capture_output=True, encoding="utf-8",
                            env=dict(os.environ, PYTHONUTF8="1"))
            data = json.loads(result.stdout)
            commit, results = data["archive"]["upstream_commit"], data["results"]
            if not isinstance(commit, str) or not commit.strip() or not isinstance(results, list):
                continue
            slugs = [row["slug"] for row in results[:5]]
            if not all(isinstance(slug, str) and slug.strip() for slug in slugs):
                continue
            rank = slugs.index(target) + 1 if target in slugs else None
            item.update(upstream_commit=commit, top_five=slugs,
                        rank=rank, status="hit" if rank else "miss")
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, RecursionError):
            pass
    return observations


def maintenance(*, run=run_check, observe=observe_harness_versions, retrieve=observe_retrieval):
    npm = shutil.which("npm") or "npm"
    checks = [
        run("project-integrity", [sys.executable, "scripts/project.py", "check"]),
        run("python-behavior", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]),
        run("npm-installer", [npm, "test"]),
        run("npm-pack-dry-run", [npm, "pack", "--dry-run"]),
    ]
    team = str(SKILL / "scripts" / "research_team.py")
    checks.append(run("scenario-discovery", [sys.executable, team, "scenarios", "--json"]))
    with tempfile.TemporaryDirectory(prefix="kaggle-maintenance-") as temporary:
        for scenario in SCENARIOS:
            destination = str(Path(temporary) / scenario)
            planned = run("scenario-plan:" + scenario,
                          [sys.executable, team, "plan", "--scenario", scenario, "--output", destination])
            checks.append(planned)
            if planned["ok"]:
                checks.append(run("scenario-validate:" + scenario,
                                  [sys.executable, team, "validate", destination]))
            else:
                checks.append({"name": "scenario-validate:" + scenario, "ok": False,
                               "returncode": None, "error": "plan_failed", "skipped": True})
    return {"schema_version": 1, "completed_at": datetime.now(timezone.utc).isoformat(),
            "ok": all(check["ok"] for check in checks), "checks": checks,
            "scope": "Deterministic integrity and research-plan smoke checks; no LLM, training or Kaggle submission.",
            "upstream_review": "Separate Review upstream archive workflow creates a PR only for new commits.",
            "harness_versions": observe(), "scenario_retrieval": retrieve()}


def render_summary(report):
    lines = ["## Daily maintenance", "", "Result: **" + ("passed" if report["ok"] else "failed") + "**",
             "", report["scope"], "", "| Check | Result |", "|---|---|"]
    for check in report["checks"]:
        state = "passed" if check["ok"] else ("blocked (plan failed)" if check.get("skipped") else "failed")
        lines.append("| " + check["name"] + " | " + state + " |")
    if report.get("scenario_retrieval"):
        lines.extend(["", "### Historical question retrieval (informational)", "",
                      "Position of the scenario competition in the first five search results.",
                      "Other matches are unjudged. See report.json for queries and results.", "",
                      "| Scenario | Position |", "|---|---|"])
        for item in report["scenario_retrieval"]:
            lines.append(f"| {item['scenario']} | {item['rank'] or item['status']} |")
    if "harness_versions" in report:
        lines.extend(["", "### Harness registry observations", "",
                      "Registry tags are informational, not compatibility tests; latest may omit prereleases.", "",
                      "| Package | Pinned | Registry tags | Compared with latest |", "|---|---|---|---|"])
        for item in report["harness_versions"]:
            tags = ", ".join(f"{key}: {value}" for key, value in sorted(item["dist_tags"].items())) or "unknown"
            lines.append(f"| {item['package']} | {item['pinned']} | {tags} | {item['status']} |")
    lines.extend(["", report["upstream_review"], "", "Full command output is available in the Actions log.", ""])
    return "\n".join(lines)


def write_report(report, output, *, github_summary=None):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = render_summary(report)
    (output / "summary.md").write_text(summary, encoding="utf-8")
    if github_summary:
        with Path(github_summary).open("a", encoding="utf-8") as target:
            target.write(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "cache" / "daily-maintenance")
    args = parser.parse_args()
    report = maintenance()
    write_report(report, args.output, github_summary=os.environ.get("GITHUB_STEP_SUMMARY"))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
