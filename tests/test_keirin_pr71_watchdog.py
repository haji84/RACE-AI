"""No-network regression for recurring PR71 main-only schedule fallback."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from scripts.keirin_pr71_watchdog import inspect_workflow_runs, WatchdogError

ROOT = Path(__file__).resolve().parents[1]
WATCHDOG = ROOT / ".github/workflows/keirin-pr71-watchdog.yml"
PRODUCER = ROOT / ".github/workflows/keirin-pr71-owner-autonomous.yml"
FIXED = datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc)


def run(*, minutes_ago=10, event="schedule", status="completed",
        branch="main", run_id=1):
    return {
        "id": run_id,
        "event": event,
        "head_branch": branch,
        "status": status,
        "created_at": (FIXED-timedelta(minutes=minutes_ago)).isoformat(),
    }


def result(*rows, total=None):
    return inspect_workflow_runs({
        "total_count": len(rows) if total is None else total,
        "workflow_runs": list(rows),
    }, now=FIXED)


class WatchdogDecisionTests(unittest.TestCase):
    def test_empty_schedule_and_dispatch_runs_trigger_one_backup(self):
        report = result()
        self.assertEqual(report["decision"], "DISPATCH_MISSING_TRUSTED_PRODUCER")
        self.assertEqual(report["active_main_producer_runs"], 0)
        self.assertFalse(report["real_forecast_claimed"])

    def test_unobserved_five_minute_ticks_are_not_successes(self):
        record = result()
        audit = record["source_free_schedule_audit"]
        self.assertEqual(audit["lookback_minutes"], 35)
        self.assertEqual(audit["grace_minutes"], 3)
        self.assertEqual(audit["nominal_five_minute_ticks"], 6)
        self.assertEqual(audit["schedule_runs_observed"], 0)
        self.assertEqual(audit["nominal_ticks_without_observed_event"], 6)
        self.assertTrue(audit["history_page_complete"])
        self.assertFalse(audit["scheduler_root_cause_proven"])
        self.assertFalse(audit["actual_start_or_forecast_proven"])

    def test_scheduled_and_manually_triggered_runs_not_conflated(self):
        record = result(
            run(minutes_ago=10, event="schedule", run_id=1),
            run(minutes_ago=20, event="workflow_dispatch", run_id=2),
        )
        audit = record["source_free_schedule_audit"]
        self.assertEqual(audit["schedule_runs_observed"], 1)
        self.assertEqual(audit["manual_dispatch_runs_observed"], 1)
        self.assertEqual(audit["nominal_ticks_without_observed_event"], 5)

    def test_incomplete_github_history_never_claims_missing_ticks(self):
        record = result(run(minutes_ago=10), total=55)
        audit = record["source_free_schedule_audit"]
        self.assertFalse(audit["history_page_complete"])
        self.assertIsNone(audit["nominal_ticks_without_observed_event"])

    def test_exhaustively_scoped_event_totals_allow_recent_gap_audit(self):
        report = inspect_workflow_runs({
            "total_count": 55, "schedule_total_count": 55,
            "dispatch_total_count": 0,
            "workflow_runs": [
                run(minutes_ago=minutes, run_id=i+1)
                for i, minutes in enumerate([5, 10, 15, 20, 25, 30]
                                            + list(range(36, 60)))
            ],
        }, now=FIXED)
        audit = report["source_free_schedule_audit"]
        self.assertTrue(audit["history_page_complete"])
        self.assertEqual(audit["schedule_runs_observed"], 6)
        self.assertEqual(audit["nominal_ticks_without_observed_event"], 0)

    def test_truncated_event_page_does_not_invent_schedule_gaps(self):
        report = inspect_workflow_runs({
            "total_count": 70, "schedule_total_count": 70,
            "dispatch_total_count": 0,
            "workflow_runs": [
                run(minutes_ago=minutes, run_id=i+1)
                for i, minutes in enumerate(range(5, 35))
            ],
        }, now=FIXED)
        self.assertFalse(report["source_free_schedule_audit"]["history_page_complete"])
        self.assertIsNone(report["source_free_schedule_audit"]["nominal_ticks_without_observed_event"])

    def test_inconsistent_event_totals_fail_closed(self):
        with self.assertRaises(WatchdogError):
            inspect_workflow_runs({
                "total_count": 4, "schedule_total_count": 3,
                "dispatch_total_count": 0, "workflow_runs": []
            }, now=FIXED)

    def test_recent_main_primary_schedule_skips_backup(self):
        self.assertEqual(
            result(run(minutes_ago=10))["decision"],
            "SKIP_RECENT_TRUSTED_PRODUCER"
        )

    def test_missed_5min_windows_dispatch_even_before_old_26min_threshold(self):
        self.assertEqual(result(run(minutes_ago=13))["decision"],
                         "DISPATCH_MISSING_TRUSTED_PRODUCER")
        self.assertEqual(result(run(minutes_ago=26))["decision"],
                         "DISPATCH_MISSING_TRUSTED_PRODUCER")

    def test_recent_main_workflow_dispatch_also_skips_backup(self):
        self.assertEqual(
            result(run(minutes_ago=5, event="workflow_dispatch"))["decision"],
            "SKIP_RECENT_TRUSTED_PRODUCER"
        )

    def test_active_producer_is_not_started_again_even_if_old(self):
        self.assertEqual(
            result(run(minutes_ago=120, status="in_progress"))["decision"],
            "HOLD_ACTIVE_TRUSTED_PRODUCER"
        )

    def test_old_completed_run_is_not_current_coverage(self):
        self.assertEqual(
            result(run(minutes_ago=27))["decision"],
            "DISPATCH_MISSING_TRUSTED_PRODUCER"
        )

    def test_pull_request_and_push_ci_never_count_as_real_cycle(self):
        r = result(
            run(minutes_ago=1, event="push", run_id=1),
            run(minutes_ago=2, event="pull_request", run_id=2),
            run(minutes_ago=7, branch="other", run_id=3),
        )
        self.assertEqual(r["decision"], "DISPATCH_MISSING_TRUSTED_PRODUCER")
        self.assertEqual(r["trusted_main_producer_runs_examined"], 0)

    def test_invalid_remote_metadata_fails_closed(self):
        with self.assertRaises(WatchdogError):
            inspect_workflow_runs({"total_count": 1, "workflow_runs": []}, now=FIXED)
        with self.assertRaises(WatchdogError):
            result(run(minutes_ago=-5))
        with self.assertRaises(WatchdogError):
            result({"id": 1, "event": "schedule", "head_branch": "main",
                    "created_at": "not-a-timestamp", "status": "completed"})
        with self.assertRaises(WatchdogError):
            result({"id": 1, "event": "schedule", "head_branch": "main",
                    "created_at": FIXED.isoformat(), "status": "unknown"})


class WatchdogAccessBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.workflow = WATCHDOG.read_text(encoding="utf-8")
        self.producer = PRODUCER.read_text(encoding="utf-8")
        self.public_job, self.privileged = self.workflow.split(
            "\n  trusted-fallback:\n", 1)

    def test_expected_schedules_and_trusted_completion_only(self):
        text = self.workflow
        self.assertIn("1-56/5 * * * *", text)
        self.assertNotIn("25,55 * * * *", text)
        self.assertIn("keirin-pr71-monitored-watchdog-main", text)
        self.assertIn("workflow_run:", text)
        self.assertIn("KEIRIN hourly personal research canary", text)
        for check in (
            "github.event.workflow_run.event == 'schedule'",
            "github.event.workflow_run.conclusion == 'success'",
            "github.event.workflow_run.head_branch == 'main'",
            "github.event.workflow_run.head_repository.full_name == 'haji84/RACE-AI'",
            "github.ref == 'refs/heads/main'",
            "github.repository == 'haji84/RACE-AI'",
        ):
            self.assertIn(check, text)

    def test_staggered_watchdog_does_not_change_single_writer_or_permissions(self):
        text = self.workflow
        self.assertIn("1-56/5 * * * *", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("keirin-pr71-monitored-watchdog-main", text)
        self.assertIn("HOLD_ACTIVE_TRUSTED_PRODUCER", text)
        self.assertIn("SKIP_RECENT_TRUSTED_PRODUCER", text)
        self.assertIn("DISPATCH_MISSING_TRUSTED_PRODUCER", text)
        self.assertNotIn("secrets.", text)

    def test_single_dispatch_never_runs_from_untrusted_pr(self):
        self.assertIn("github.event_name == 'pull_request'", self.public_job)
        self.assertIn("permissions:\n  contents: read", self.workflow)
        self.assertNotIn("actions: write", self.public_job)
        self.assertIn("actions: write", self.privileged)
        self.assertIn("github.event_name == 'push'", self.privileged)
        self.assertNotIn("github.event_name == 'pull_request'", self.privileged)
        self.assertNotIn("pull_request_target:", self.workflow)
        self.assertEqual(
            self.privileged.count("actions/workflows/keirin-pr71-owner-autonomous.yml/dispatches"),
            1)
        self.assertIn("keirin-pr71-monitored-watchdog-main", self.workflow)
        self.assertIn("cancel-in-progress: false", self.workflow)
        self.assertIn("DISPATCH_MISSING_TRUSTED_PRODUCER", self.privileged)
        self.assertIn("HOLD_PR71_WORKFLOW_NOT_ACTIVE", self.privileged)
        self.assertIn("HOLD_MAIN_MOVED_NO_PRODUCER_DISPATCH", self.privileged)
        self.assertEqual(self.privileged.count("if: steps.main-preflight.outputs.eligible == 'true'"), 2)

    def test_dt_r1_handoff_reuses_the_main_only_watchdog_dispatch_role(self):
        self.assertIn("'KEIRIN result updates'", self.workflow.split('permissions:', 1)[0])
        self.assertIn('branches: [main]', self.workflow.split('  push:', 1)[0])
        self.assertIn("github.event.workflow_run.path == '.github/workflows/keirin-result-live.yml'",
                      self.privileged)
        self.assertIn("github.event.workflow_run.path == '.github/workflows/keirin-personal-hourly-canary.yml'",
                      self.privileged)
        self.assertNotIn("github.event.workflow_run.name", self.privileged)
        self.assertIn("github.event.workflow_run.event == 'workflow_dispatch'", self.privileged)
        self.assertIn("startsWith(github.event.workflow_run.display_title, 'KEIRIN sealed ')", self.privileged)
        self.assertEqual(self.workflow.count('actions: write'), 1)
        self.assertNotIn('python -m scripts.keirin_dt_r1_actions_followup', self.public_job)
        self.assertIn('python -m scripts.keirin_dt_r1_actions_followup', self.privileged)

    def test_pending_trusted_work_is_preserved_and_pr71_runs_first(self):
        concurrency = self.workflow.split("\nconcurrency:\n", 1)[1].split("\njobs:", 1)[0]
        self.assertIn("queue: max", concurrency)
        self.assertIn("keirin-pr71-monitored-watchdog-pr-{0}", concurrency)
        self.assertLess(self.privileged.index("Dispatch pre-existing production workflow"),
                        self.privileged.index("Advance verified DT-R1 forecast stages"))

    def test_scheduled_site_result_recovery_reuses_only_the_protected_dispatch_role(self):
        name = "Recover missing GORICAL official results after the scheduled public Site update"
        gate = self.privileged.split("    runs-on:", 1)[0]
        route = gate.split("github.event.workflow_run.path == '.github/workflows/keirin-public-site-results.yml'", 1)[1]
        route = route.split(") ||", 1)[0]
        self.assertIn("github.event.workflow_run.event == 'schedule'", route)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", route)
        self.assertIn("github.event.workflow_run.run_attempt == 1", route)
        self.assertIn("github.event.workflow_run.head_repository.id == 1416489937", route)
        recovery = self.privileged.split(name, 1)[1].split("      - name:", 1)[0]
        self.assertIn("--repo \"$GITHUB_WORKSPACE\" --dispatch", recovery)
        self.assertIn("GH_TOKEN: ${{ github.token }}", recovery)
        self.assertIn("RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED: 'true'", recovery)
        bot_route = gate.split("github.event.action != 'keirin-gorical-line-hold-results-ready'", 1)[1].split(')))', 1)[0]
        for check in ("github.ref_protected", "github.run_attempt == '1'", "github.actor_id == '41898282'",
                      "github.actor == 'github-actions[bot]'"):
            self.assertIn(check, bot_route)
        self.assertIn("github.event.action == 'keirin-gorical-line-hold-results-ready'", recovery)
        self.assertNotIn("secrets.", recovery)
        self.assertNotIn(name, self.public_job)
        self.assertEqual(self.workflow.count("actions: write"), 1)

    def test_site_recheck_accepts_only_the_bot_on_its_expected_protected_checkout(self):
        trigger = self.workflow.split("  workflow_dispatch:\n", 1)
        self.assertEqual(len(trigger), 2)
        inputs = trigger[1].split("  repository_dispatch:", 1)[0]
        self.assertEqual(re.findall(r"^      (\w+):$", inputs, re.MULTILINE),
                         ["gorical_site_run_id", "gorical_site_retry_head", "gorical_site_recheck_origin"])
        gate = self.privileged.split("    if: >-\n", 1)[1].split("    runs-on:", 1)[0]
        gate = " ".join(gate.split()).replace("&&", " and ").replace("||", " or ")
        gate = re.sub(r"!(?!=)", " not ", gate)
        checkout = "a" * 40

        def allowed(*, actor="github-actions[bot]", actor_id="41898282", ref="refs/heads/main",
                    protected=True, expected=checkout, source="47348623488", origin="47348815203", attempt="1", s3=""):
            github = SimpleNamespace(repository="haji84/RACE-AI", repository_id="1416489937", ref=ref,
                                     ref_protected=protected, run_attempt=attempt, actor=actor, actor_id=actor_id,
                                     event_name="workflow_dispatch", sha=checkout)
            settings = SimpleNamespace(RACE_AI_AB_SOURCE_S3_PREFIX=s3, RACE_AI_KEIRIN_AB_AUTOGEN_ENABLED="")
            fields = SimpleNamespace(gorical_site_run_id=source, gorical_site_retry_head=expected,
                                     gorical_site_recheck_origin=origin)
            return bool(eval(gate, {"__builtins__": {}}, {"github": github, "vars": settings, "inputs": fields}))

        self.assertTrue(allowed())
        for changed in (dict(actor="haji84"), dict(actor_id="42"), dict(protected=False), dict(ref="refs/heads/foo"),
                        dict(expected="b" * 40), dict(attempt="2"), dict(s3="unapproved"), dict(source=""),
                        dict(origin="")):
            with self.subTest(changed=changed):
                self.assertFalse(allowed(**changed))
        concurrency = self.workflow.split("\nconcurrency:\n", 1)[1].split("\njobs:", 1)[0]
        self.assertIn("'keirin-gorical-site-result-recovery'", concurrency)
        self.assertIn("inputs.gorical_site_retry_head == github.sha", concurrency)
        steps = self.privileged.split("    steps:\n", 1)[1]
        route, *other_steps = steps.split("      - name:")[1:]
        self.assertIn("github.event_name == 'workflow_dispatch'", route)
        self.assertIn("scripts.keirin_gorical_site_result_recovery", route)
        self.assertTrue(all("        if:" in step for step in other_steps))
        self.assertFalse(any("github.event_name == 'workflow_dispatch'" in step for step in other_steps))
        self.assertEqual(self.workflow.count("actions: write"), 1)

    def test_explicit_readback_signal_only_enters_the_sealed_job_step(self):
        triggers = self.workflow.split('permissions:', 1)[0]
        events = triggers.split('  repository_dispatch:', 1)[1].split('  push:', 1)[0]
        accepted = events.split('[')[1].split(']')[0]
        sealed = ('keirin-sealed-readback-finished', 'keirin-dt-r1-prospective-finished', 'keirin-dt-r1-retained')
        results = ('keirin-official-sp-settled', 'keirin-dt-r1-registered-result-finished',
                   'keirin-gorical-line-hold-results-ready')
        self.assertCountEqual((part.strip() for part in accepted.split(',')), (*sealed, *results))
        followup = self.privileged.split('Advance verified DT-R1 forecast stages', 1)[1].split('      - name:', 1)[0]
        self.assertIn("github.event_name == 'repository_dispatch'", followup)
        for event in sealed:
            self.assertIn(event, followup)
        for event in results:
            self.assertNotIn(event, followup)
        original = self.privileged.split('Verify current protected main and original PR71 producer active', 1)[1]
        original = original.split('shell: bash', 1)[0]
        self.assertIn("github.event_name == 'schedule' || github.event_name == 'push'", original)
        self.assertIn("github.event_name == 'workflow_run'", original)
        self.assertNotIn("github.event_name != 'workflow_run'", original)

    def test_overnight_result_recovery_reuses_existing_main_dispatch_lane(self):
        name = "Recover previous-day GORICAL official result gaps"
        step = self.privileged.split(name, 1)[1].split("      - name:", 1)[0]
        for gate in (
            "github.ref_protected",
            "github.run_attempt == '1'",
            "github.event.schedule == '1-56/5 * * * *'",
            "github.event.workflow_run.path == '.github/workflows/keirin-nationwide-ab-auto.yml'",
        ):
            self.assertIn(gate, step)
        self.assertNotIn("repository_dispatch", step)
        self.assertNotIn("workflow_dispatch", step)
        self.assertIn('TZ=Asia/Tokyo date', step)
        self.assertIn('continue-on-error: true', step)
        self.assertIn("scripts.keirin_gorical_overnight_result_recovery", step)
        self.assertIn("tests.test_gorical_overnight_result_recovery", self.public_job)
        self.assertEqual(self.workflow.count("actions: write"), 1)

    def test_pdca_completion_only_wakes_existing_overnight_result_step(self):
        release = "github.event.workflow_run.path == '.github/workflows/keirin-pr71-owner-autonomous.yml'"
        event = self.workflow.split('  workflow_run:', 1)[1].split('  workflow_dispatch:', 1)[0]
        self.assertIn('KEIRIN PR71 GitHub-only forecast and PDCA', event)
        gate, steps = self.privileged.split('\n    steps:', 1)
        self.assertIn(release, gate)
        route = gate.split(release, 1)[1].split(') ||', 1)[0]
        for required in ("event == 'schedule'", "conclusion == 'success'", "head_branch == 'main'",
                         'run_attempt == 1', 'actor.id == 173585154', 'workflow_id == 412273895',
                         'repository.id == 1416489937', 'head_repository.id == 1416489937'):
            self.assertIn(required, route)
        self.assertEqual(steps.count(release), 1)
        wake = steps.split('Recover previous-day GORICAL official result gaps', 1)[1]
        self.assertIn(release, wake.split('      - name:', 1)[0])
        for name in ('Check official originals', 'Check the first daily DT-R1 forecast',
                     'Check registered prospective studies', 'Start public forecasts'):
            source = steps.split(name, 1)[1].split('      - name:', 1)[0]
            self.assertIn('keirin-nationwide-ab-auto.yml', source)
            self.assertNotIn(release, source)

    def test_pdca_runner_only_allocated_for_nighttime_server_completion(self):
        gate = self.privileged.split('\n    runs-on:', 1)[0]
        pdca = gate.split("path == '.github/workflows/keirin-pr71-owner-autonomous.yml'", 1)[1]
        pdca = pdca.split("\n        (github.event_name", 1)[0]
        hours = re.findall(r"contains\(github\.event\.workflow_run\.updated_at, '(T[0-9]{2}:)'\)", pdca)
        self.assertEqual(hours, [f'T{hour:02}:' for hour in range(15, 23)])
        self.assertEqual(pdca.count('github.event.workflow_run.updated_at'), len(hours))
        for clock, allowed in (('2026-12-04T16:02:32Z', True), ('2026-12-04T04:00:00Z', False),
                               ('2026-12-04T22:59:59Z', True), ('2026-12-04T23:00:00Z', False), ('', False)):
            with self.subTest(clock=clock):
                self.assertEqual(any(hour in clock for hour in hours), allowed)

    def test_midnight_observer_failure_only_wakes_the_existing_overnight_step(self):
        gate, steps = self.privileged.split('\n    steps:', 1)
        marker = "github.event.workflow_run.workflow_id == 425209992"
        route = gate.split(marker, 1)[1].split('\n        (github.event_name', 1)[0]
        for required in ("head_branch == 'main'", 'repository.id == 1416489937', 'run_attempt == 1',
                         "conclusion == 'failure'", "created_at, 'T14:'", "updated_at, 'T15:'",
                         "event == 'schedule'", "event == 'workflow_dispatch'", 'KEIRIN official result observation'):
            self.assertIn(required, route)
        wake = steps.split('Recover previous-day GORICAL official result gaps', 1)[1].split('      - name:', 1)[0]
        self.assertIn(marker, wake)
        self.assertEqual(steps.count(marker), 1)
        registered = steps.split('Check registered prospective studies', 1)[1].split('      - name:', 1)[0]
        self.assertIn("conclusion == 'success'", registered)
        self.assertIn("startsWith(github.event.workflow_run.display_title, 'KEIRIN registered result ')", registered)
        capture = steps.split('Check for a verified gap in the official capture schedule', 1)[1].split('      - name:', 1)[0]
        self.assertIn("github.event.workflow_run.conclusion == 'success'", capture)

    def test_no_secret_access_vendor_network_or_new_predictor(self):
        self.assertNotIn("secrets.", self.workflow)
        self.assertNotIn("self-hosted", self.workflow)
        self.assertNotIn("curl ", self.workflow)
        self.assertNotIn("winticket.jp", self.workflow)
        self.assertNotIn("keirin.jp", self.workflow)
        self.assertNotIn("RACE_AI_STATE_KEY", self.workflow)
        self.assertNotIn("model_weights", self.workflow)
        self.assertIn("gh api", self.workflow)

    def test_existing_main_producer_safety_unchanged(self):
        self.assertIn("3,33 * * * *", self.producer)
        self.assertIn("8,13,18,23,28,38,43,48,53,58 * * * *", self.producer)
        self.assertIn("needs: config_readiness", self.producer)
        self.assertIn("github.ref == 'refs/heads/main'", self.producer)
        self.assertIn("github.event_name == 'schedule'", self.producer)
        self.assertIn("github.event_name == 'workflow_dispatch'", self.producer)
        self.assertIn("needs.github-hosted-pr71-cycle.outputs.committed == 'true'", self.producer)


if __name__ == "__main__":
    unittest.main()
