"""Check the existing GitHub official SP schedule and optionally dispatch its fallback."""

from __future__ import annotations

import argparse
from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
from hashlib import sha1, sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import NamedTuple
from urllib.parse import unquote
import zipfile
import zlib


REPO = "haji84/RACE-AI"
REPO_ID = 1416489937
REPO_API = f"repos/{REPO}"
MAIN_API = f"{REPO_API}/branches/main"
WORKFLOW = "keirin-nationwide-ab-auto.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
WORKFLOW_API = f"{REPO_API}/actions/workflows/{WORKFLOW}"
ACTIVE = ("in_progress", "queued", "requested", "pending", "waiting")
TRUSTED_EVENTS = ("schedule", "workflow_dispatch")
CAPTURE_JOB = "official-sp-capture"
READBACK_JOB = "official-sp-independent-readback"
PUBLISH_JOB = "official-sp-publish"
SETTLE_JOB = "official-sp-settle"
CAPTURE_STEP = "Register the official day and preserve future original forecasts"
PUBLISH_STEP = "Publish authenticated saved originals and day coverage without provider requests"
CAPTURE_SCHEMA = "RACE_AI_KEIRIN_GITHUB_ONLY_LIVE_AB_DAY_V1"
READBACK_SCHEMA = "RACE_AI_KEIRIN_GITHUB_ONLY_AB_SECOND_RUNNER_V1"
SAFE_SETTLEMENT_STATES = ("NO_DUE_ADMITTED_OFFICIAL_ORIGINALS", "OFFICIAL_SP_RESULT_POLL_COMPLETE",
                          "OFFICIAL_SP_SAVED_RESULT_UPDATES_PUBLISHED")
SAFE_CAPTURE_STATES = ("OFFICIAL_SP_BASELINES_ARCHIVED", "OFFICIAL_SP_DAY_REGISTERED_WITH_EXPLICIT_HOLDS")
SCHEMA = "RACE_AI_KEIRIN_OFFICIAL_SP_WATCHDOG_V1"
HOSTED_SCHEMA = "RACE_AI_KEIRIN_OFFICIAL_SP_HOSTED_SHADOW_V1"
HOSTED_WORKFLOW_REF = f"{REPO}/.github/workflows/keirin-pr71-watchdog.yml@refs/heads/main"
RECENT = timedelta(minutes=45)
BACKLOG_RECENT = timedelta(minutes=20)
JST = timezone(timedelta(hours=9))
CLOCK_SKEW = timedelta(minutes=3)
METADATA_HOLD = "HOLD_INVALID_GITHUB_METADATA"
OUTCOME_HOLD = "HOLD_CAPTURE_OUTCOME_UNVERIFIED"
JOB_HOLD = "HOLD_CAPTURE_JOB_FAILED"
LOCAL_HOLD = "HOLD_UNSAFE_LOCAL_RECEIPT"
ARTIFACT_LIMIT = 64 * 1024
CAPTURE_PROOF_LIMIT = 2_000_000
RUNS_LIMIT = 100
JOB_LOOKUP_LIMIT = 12
ARCHIVE_BRANCH = "state/keirin-encrypted-history"
LEASE_ROOT = "state/keirin/ab/official-source-continuation/v1/leases"
LEASE_SCHEMA = "RACE_AI_KEIRIN_OFFICIAL_SOURCE_CONTINUATION"
LEASE_POLICY = "EXISTING_OFFICIAL_PUBLIC_SP_20261121_V1"
ARCHIVE_TIMEOUT = "HOLD_OFFICIAL_SP_CAPTURE_ARCHIVE_FETCH_TIMEOUT"
CALENDAR_ROLLOVER_REASON = "KEIRIN_OFFICIAL_CALENDAR_REQUESTED_MONTH_NOT_DISPLAYED"
LEGACY_STOP_ROOT = "state/keirin/ab/provider-stop/v1"
LEGACY_STOP = ("2026-11-20.json", "78983856f723be165b07aefc2aee951534ff1857")
REPAIR_FILES = frozenset(("race_ai/keirin_nationwide_cipher_history.py",
                          "scripts/keirin_official_nationwide_continuation.py"))


class ArchiveTimeoutEvidence(NamedTuple):
    capture_job_end: datetime
    settlement_window: tuple[datetime, datetime]


class PublicationFailureEvidence(NamedTuple):
    capture_job_end: datetime
    readback_window: tuple[datetime, datetime] | None
    settlement_window: tuple[datetime, datetime] | None
    source_free_display_window: tuple[datetime, datetime] | None = None


class Hold(ValueError):
    """Carry only a fixed reason code to the status report."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def call_gh(args):
    environment = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
                       GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
    result = subprocess.run(
        ["gh", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=environment, timeout=15, check=False,
    )
    require(result.returncode == 0, "HOLD_GITHUB_REQUEST_FAILED")
    return result.stdout


def api(gh, path):
    return gh(("api", "--hostname", "github.com", path))


def decode(data, limit, reason):
    require(type(data) is bytes and len(data) <= limit, reason)
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeError):
        raise Hold(reason) from None
    require(type(obj) is dict, reason)
    return obj


def metadata(gh, path):
    return decode(api(gh, path), 2_000_000, METADATA_HOLD)


def utc(value, now, reason=METADATA_HOLD):
    require(isinstance(value, str), reason)
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(timestamp.tzinfo is not None, reason)
        timestamp = timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise Hold(reason) from None
    require(timestamp <= now + CLOCK_SKEW, reason)
    return timestamp


def sha(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{40}", value) is not None


def positive_id(value):
    return type(value) is int and 0 < value < 10**18


def main_head(gh):
    branch = metadata(gh, MAIN_API)
    commit = branch.get("commit")
    require(branch.get("name") == "main" and branch.get("protected") is True
            and isinstance(commit, dict) and sha(commit.get("sha")), "HOLD_MAIN_BRANCH_METADATA")
    return commit["sha"]


def active_workflow(gh):
    workflow = metadata(gh, WORKFLOW_API)
    require(workflow.get("state") == "active" and workflow.get("path") == WORKFLOW_PATH
            and positive_id(workflow.get("id")), "HOLD_WORKFLOW_METADATA")
    return workflow["id"]


def listing(obj, key, limit, reason):
    items, count = obj.get(key), obj.get("total_count")
    require(type(items) is list and type(count) is int and
            len(items) == min(limit, count)
            and all(isinstance(item, dict) for item in items), reason)
    return items, count


def validate_run(run, workflow_id):
    repository, head_repository = run.get("repository"), run.get("head_repository")
    require(run.get("head_branch") == "main" and run.get("path") == WORKFLOW_PATH
            and run.get("workflow_id") == workflow_id and positive_id(run.get("id"))
            and positive_id(run.get("run_attempt")) and sha(run.get("head_sha"))
            and isinstance(repository, dict) and repository.get("id") == REPO_ID
            and isinstance(head_repository, dict) and head_repository.get("id") == REPO_ID,
            METADATA_HOLD)


def require_idle(gh, workflow_id):
    for status in ACTIVE:
        path = f"{WORKFLOW_API}/runs?branch=main&status={status}&per_page=1"
        rows, count = listing(metadata(gh, path), "workflow_runs", 1, METADATA_HOLD)
        if count:
            validate_run(rows[0], workflow_id)
            # A transition between queue states during the query is ambiguous too.
            raise Hold("HOLD_ACTIVE_OFFICIAL_SP_WORKFLOW")


def failed_run_jobs(jobs, run, failed_job):
    require(run.get("conclusion") == "failure" and
            all(job.get("status") == "completed" and
                job.get("conclusion") in ("success", "skipped", "failure") for job in jobs) and
            [job.get("name") for job in jobs if job.get("conclusion") == "failure"] == [failed_job],
            JOB_HOLD)
    roles = (CAPTURE_JOB, READBACK_JOB, PUBLISH_JOB, SETTLE_JOB)
    selected = [job for job in jobs if job.get("name") in roles]
    require(len(selected) == len(roles) and {job["name"] for job in selected} == set(roles)
            and all(positive_id(job.get("id")) and positive_id(job.get("run_id"))
                    and job.get("run_id") == run["id"] and positive_id(job.get("run_attempt"))
                    and job.get("run_attempt") == run["run_attempt"]
                    and job.get("head_sha") == run["head_sha"] for job in selected)
            and len({job["id"] for job in selected}) == len(roles), JOB_HOLD)
    return {job["name"]: job for job in selected}


def job_window(job, now, created, updated):
    started = utc(job.get("started_at"), now, JOB_HOLD)
    finished = utc(job.get("completed_at"), now, JOB_HOLD)
    require(created <= started <= finished <= updated, JOB_HOLD)
    return started, finished


def publication_failure_jobs(jobs, run, now, created, updated, capture_started, capture_finished):
    """Identify the failed display job and preserve the trusted source evidence windows."""
    by_name = failed_run_jobs(jobs, run, PUBLISH_JOB)
    require(by_name[CAPTURE_JOB]["conclusion"] == "success", JOB_HOLD)

    def window(name):
        return job_window(by_name[name], now, created, updated)

    capture_job = window(CAPTURE_JOB)
    publication = window(PUBLISH_JOB)
    require(capture_job[0] <= capture_started <= capture_finished <= capture_job[1] <= publication[0],
            JOB_HOLD)
    settle_job = by_name[SETTLE_JOB]
    settlement = settle_job["conclusion"]
    readback_job = by_name[READBACK_JOB]
    if readback_job["conclusion"] == "skipped":
        require(readback_job.get("steps") == [] and run["event"] == "workflow_dispatch"
                and run["run_attempt"] == 1 and settlement == "success", JOB_HOLD)
        settlement_window = window(SETTLE_JOB)
        require(publication[1] <= settlement_window[0], JOB_HOLD)
        return PublicationFailureEvidence(capture_job[1], None, settlement_window)
    readback = window(READBACK_JOB)
    require(readback_job["conclusion"] == "success"
            and capture_job[1] <= readback[0] <= readback[1] <= publication[0], JOB_HOLD)
    if settlement == "success":
        return PublicationFailureEvidence(capture_job[1], readback, window(SETTLE_JOB))
    require(settlement == "skipped", JOB_HOLD)
    if run["event"] == "schedule":
        return PublicationFailureEvidence(capture_job[1], readback, None)
    require(run["event"] == "workflow_dispatch" and run["run_attempt"] == 1
            and settle_job.get("steps") == [], JOB_HOLD)
    # A capture-only dispatch skips settlement by design. Confirm the test gate and
    # the exact failed display step before considering its separate failure receipt.
    tests = [job for job in jobs if job.get("name") == "source-free-tests"]
    require(len(tests) == 1 and tests[0].get("conclusion") == "success"
            and tests[0].get("run_id") == run["id"] and tests[0].get("run_attempt") == run["run_attempt"]
            and tests[0].get("head_sha") == run["head_sha"]
            and job_window(tests[0], now, created, updated)[1] <= capture_job[0], JOB_HOLD)
    steps = by_name[PUBLISH_JOB].get("steps")
    require(type(steps) is list and len(steps) <= 50 and all(isinstance(step, dict)
            and step.get("status") == "completed" for step in steps), JOB_HOLD)
    failures = [step for step in steps if step.get("conclusion") == "failure"]
    require(len(failures) == 1 and failures[0].get("name") == PUBLISH_STEP, JOB_HOLD)
    _, step_finished = job_window(failures[0], now, *publication)
    return PublicationFailureEvidence(capture_job[1], readback, None, (step_finished, publication[1]))


def archive_timeout_jobs(jobs, run, now, created, updated, started, finished):
    by_name = failed_run_jobs(jobs, run, CAPTURE_JOB)
    require(run["event"] == "workflow_dispatch" and run["run_attempt"] == 1
            and by_name[SETTLE_JOB]["conclusion"] == "success"
            and by_name[READBACK_JOB]["conclusion"] == by_name[PUBLISH_JOB]["conclusion"] == "skipped", JOB_HOLD)
    capture = job_window(by_name[CAPTURE_JOB], now, created, updated)
    settlement = job_window(by_name[SETTLE_JOB], now, created, updated)
    require(capture[0] <= started <= finished <= capture[1] <= settlement[0], JOB_HOLD)
    return ArchiveTimeoutEvidence(capture[1], settlement)


def capture_times(gh, run, now, created, updated, recovery_run_id=None):
    path = f"{REPO_API}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"
    jobs, total = listing(metadata(gh, path), "jobs", 100, METADATA_HOLD)
    captures = [job for job in jobs if job.get("name") == CAPTURE_JOB]
    require(total == len(jobs) and len(captures) == 1, OUTCOME_HOLD)
    capture = captures[0]
    require(capture.get("run_id") == run["id"] and capture.get("run_attempt") == run["run_attempt"]
            and capture.get("head_sha") == run["head_sha"] and capture.get("status") == "completed",
            OUTCOME_HOLD)
    outer_success = run.get("conclusion") in ("success", "skipped")
    recovery_failure = run["id"] == recovery_run_id and capture.get("conclusion") == "failure"
    require(capture.get("conclusion") == "success" or
            (outer_success and capture.get("conclusion") == "skipped") or recovery_failure, JOB_HOLD)
    if capture["conclusion"] == "skipped":
        return None
    steps = capture.get("steps")
    require(type(steps) is list and len(steps) <= 50 and all(isinstance(row, dict) for row in steps),
            OUTCOME_HOLD)
    step = [row for row in steps if row.get("name") == CAPTURE_STEP]
    require(len(step) == 1 and step[0].get("status") == "completed"
            and step[0].get("conclusion") == ("failure" if recovery_failure else "success"), OUTCOME_HOLD)
    started = utc(step[0].get("started_at"), now, OUTCOME_HOLD)
    finished = utc(step[0].get("completed_at"), now, OUTCOME_HOLD)
    require(created <= started <= finished <= updated, OUTCOME_HOLD)
    evidence = None
    if recovery_failure:
        evidence = archive_timeout_jobs(jobs, run, now, created, updated, started, finished)
    elif not outer_success:
        evidence = publication_failure_jobs(jobs, run, now, created, updated, started, finished)
    return started, finished, evidence


def latest_capture(gh, workflow_id, now, recovery_run_id=None):
    path = f"{WORKFLOW_API}/runs?branch=main&per_page={RUNS_LIMIT}"
    rows, total = listing(metadata(gh, path), "workflow_runs", RUNS_LIMIT, METADATA_HOLD)
    trusted, dates, seen = [], [], set()
    for run in rows:
        validate_run(run, workflow_id)
        require(run["id"] not in seen, METADATA_HOLD)
        seen.add(run["id"])
        created = utc(run.get("created_at"), now)
        dates.append(created)
        if run.get("status") in ACTIVE:
            raise Hold("HOLD_ACTIVE_OFFICIAL_SP_WORKFLOW")
        require(run.get("status") == "completed", METADATA_HOLD)
        if run.get("event") in TRUSTED_EVENTS:
            updated = utc(run.get("updated_at"), now)
            require(created <= updated, METADATA_HOLD)
            trusted.append((updated, created, run))
    if total > len(rows):
        # The protected source lease allows a capture on its first attempt only.
        require(min(dates) <= now - RECENT, "HOLD_INCOMPLETE_RECENT_HISTORY")

    latest = None
    trusted.sort(key=lambda row: (row[0], row[2]["id"]), reverse=True)
    for number, (updated, created, run) in enumerate(trusted):
        if latest and updated < latest[2]:
            break
        require(number < JOB_LOOKUP_LIMIT, "HOLD_CAPTURE_LOOKUP_LIMIT")
        times = capture_times(gh, run, now, created, updated, recovery_run_id)
        if times and (latest is None or times[1] > latest[2]):
            latest = run, *times
    require(latest is not None, "HOLD_NO_VERIFIED_CAPTURE_HISTORY")
    return latest


def safe_job_report(gh, run, now, artifact, member, first_upload, last_upload=None,
                    *, artifact_prefix="keirin-official-sp"):
    capture_proof = artifact_prefix == "keirin-official-sp" and (artifact, member) in (
        ("receipt", "summary.json"), ("readback", "keirin-git-independent.json"))
    limit = CAPTURE_PROOF_LIMIT if capture_proof else ARTIFACT_LIMIT
    receipt_name = f"{artifact_prefix}-{artifact}-{run['id']}"
    path = f"{REPO_API}/actions/runs/{run['id']}/artifacts?name={receipt_name}&per_page=1"
    receipts, total = listing(metadata(gh, path), "artifacts", 1, OUTCOME_HOLD)
    require(total == 1, OUTCOME_HOLD)
    receipt = receipts[0]
    source = receipt.get("workflow_run")
    size = receipt.get("size_in_bytes")
    require(receipt.get("name") == receipt_name and receipt.get("expired") is False
            and positive_id(receipt.get("id")) and type(size) is int and 0 < size <= limit
            and isinstance(source, dict) and source.get("id") == run["id"]
            and source.get("head_branch") == "main" and source.get("head_sha") == run["head_sha"]
            and source.get("head_repository_id") == source.get("repository_id") == REPO_ID, OUTCOME_HOLD)
    uploaded = utc(receipt.get("created_at"), now, OUTCOME_HOLD)
    require(first_upload <= uploaded and (last_upload is None or uploaded <= last_upload), OUTCOME_HOLD)
    raw = api(gh, f"{REPO_API}/actions/artifacts/{receipt['id']}/zip")
    require(type(raw) is bytes and len(raw) == size and
            receipt.get("digest") == "sha256:" + sha256(raw).hexdigest(), OUTCOME_HOLD)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            require(len(entries) == 1 and entries[0].filename == member
                    and entries[0].file_size <= limit, OUTCOME_HOLD)
            return decode(archive.read(entries[0]), limit, OUTCOME_HOLD)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error):
        raise Hold(OUTCOME_HOLD) from None


def baseline_receipt_ids(rows, count, day, *, readback=False):
    require(type(rows) is list and len(rows) == count, OUTCOME_HOLD)
    found = {}
    for row in rows:
        require(isinstance(row, dict), OUTCOME_HOLD)
        race, digest = row.get("race_id"), row.get("cipher_sha256")
        require(type(race) is str and re.fullmatch(r"[0-9]{12}", race) is not None
                and race.startswith(day.replace("-", "")) and race not in found
                and type(digest) is str and re.fullmatch(r"[a-f0-9]{64}", digest) is not None
                and (not readback or row.get("state") == "SECOND_RUNNER_GITHUB_SHA_CONFIRMED"), OUTCOME_HOLD)
        found[race] = digest
    return found


def require_publication_failure_proof(gh, run, now, summary, evidence, capture_step_window):
    _, readback_window, settlement_window, display_window = evidence
    day = summary.get("day_jst")
    if readback_window is None:
        zero_counts = ("new_A_B_sealed", "new_A_B_git_archived", "new_conditioned_A_B_git_archived",
                       "new_unadmitted_line_cards_archived", "condition_trials_frozen", "paired_comparable_races")
        require(summary.get("state") == "OFFICIAL_SP_DAY_REGISTERED_WITH_EXPLICIT_HOLDS"
                and summary.get("new_encrypted_originals") == []
                and all(type(summary.get(key)) is int and summary[key] == 0 for key in zero_counts)
                and not any(summary["statuses"].get(status) for status in (
                    "A_B_ARCHIVED_AWAITING_INDEPENDENT_READBACK", "FROZEN_ARCHIVE_UNVERIFIED")),
                OUTCOME_HOLD)
    else:
        count = summary.get("new_A_B_git_archived")
        requests = summary.get("source_requests")
        require(type(count) is int and type(requests) is int and 0 < count <= requests <= 300
                and type(summary.get("new_A_B_sealed")) is int and summary["new_A_B_sealed"] == count
                and summary.get("state") == "OFFICIAL_SP_BASELINES_ARCHIVED", OUTCOME_HOLD)
        originals = baseline_receipt_ids(summary.get("new_encrypted_originals"), count, day)
        readback = safe_job_report(gh, run, now, "readback", "keirin-git-independent.json", *readback_window)
        require(readback.get("schema") == READBACK_SCHEMA and readback.get("day_jst") == day
                and all(type(readback.get(key)) is int and readback[key] == count
                        for key in ("new_archived", "independently_verified"))
                and baseline_receipt_ids(readback.get("records"), count, day, readback=True) == originals,
                OUTCOME_HOLD)
    if display_window is not None:
        display = safe_job_report(gh, run, now, "display", "summary.json", *display_window)
        require(display.get("schema") == CAPTURE_SCHEMA and display.get("day_jst") == day
                and display.get("state") == "HOLD_OFFICIAL_CONTINUATION_RUNTIME_OR_CONTRACT_FAILED"
                and type(display.get("source_requests")) is int and display["source_requests"] == 0
                and display.get("provider_denied") is False
                and display.get("source_or_forecast_plaintext_exposed") is False, OUTCOME_HOLD)
        _, entries = source_leases(gh, day)
        closed_source_lease(gh, run, now, day, CAPTURE_JOB, entries, capture_step_window, summary["source_requests"])
        require(not any(name.startswith(f"{run['id']}.{SETTLE_JOB}.") for name in entries), OUTCOME_HOLD)
    if settlement_window is None:
        return
    settlement = safe_job_report(gh, run, now, "settlement", "summary.json", *settlement_window)
    require(settlement.get("provider_denied") is not True
            and settlement.get("state") != "HOLD_OFFICIAL_SP_PROVIDER_STOP", "HOLD_CAPTURE_PROVIDER_STOP")
    requests = settlement.get("source_requests")
    no_provider_tick = settlement.get("no_provider_tick")
    lease_failed = settlement.get("source_lease_finish_failed")
    # A healthy tick with no provider work never opens the lazy source lease.
    no_lease = requests == 0 and no_provider_tick is True and lease_failed is None
    check_lease = readback_window is None
    require(settlement.get("day_jst") == day and settlement.get("state") in SAFE_SETTLEMENT_STATES
            and settlement.get("provider_denied") is False and settlement.get("source_unavailable") is False
            and type(requests) is int and 0 <= requests <= 300 and type(no_provider_tick) is bool
            and (not no_provider_tick or requests == 0)
            and (no_lease or lease_failed is False or (check_lease and lease_failed is None)),
            "HOLD_CAPTURE_STOPPING_STATE")
    if check_lease:
        _, entries = source_leases(gh, day)
        closed_source_lease(gh, run, now, day, CAPTURE_JOB, entries, capture_step_window, summary["source_requests"])
        if no_provider_tick:
            require(not any(name.startswith(f"{run['id']}.{SETTLE_JOB}.") for name in entries), OUTCOME_HOLD)
        else:
            closed_source_lease(gh, run, now, day, SETTLE_JOB, entries, settlement_window, requests)


def archive_lease_receipt(gh, entry):
    require(isinstance(entry, dict) and entry.get("type") == "file" and sha(entry.get("sha"))
            and type(entry.get("size")) is int and 0 < entry["size"] <= 8192, OUTCOME_HOLD)
    digest, size = entry["sha"], entry["size"]
    blob = metadata(gh, f"{REPO_API}/git/blobs/{digest}")
    content = blob.get("content")
    require(blob.get("sha") == digest and blob.get("size") == size and blob.get("encoding") == "base64"
            and isinstance(content, str) and len(content) <= 12000, OUTCOME_HOLD)
    try:
        raw = b64decode("".join(content.splitlines()), validate=True)
    except (Base64Error, ValueError):
        raise Hold(OUTCOME_HOLD) from None
    require(len(raw) == size and sha1(f"blob {size}\0".encode() + raw).hexdigest() == digest, OUTCOME_HOLD)
    return decode(raw, 8192, OUTCOME_HOLD)


def source_leases(gh, day):
    branch = metadata(gh, f"{REPO_API}/branches/{ARCHIVE_BRANCH.replace('/', '%2F')}")
    commit = branch.get("commit")
    require(branch.get("name") == ARCHIVE_BRANCH and isinstance(commit, dict) and sha(commit.get("sha")), OUTCOME_HOLD)
    raw = api(gh, f"{REPO_API}/contents/{LEASE_ROOT}/{day}?ref={commit['sha']}")
    require(type(raw) is bytes and len(raw) <= 1_000_000, OUTCOME_HOLD)
    try:
        listing = json.loads(raw)
    except (ValueError, UnicodeError):
        raise Hold(OUTCOME_HOLD) from None
    # The contents endpoint lists at most 1,000 entries. A truncated day cannot establish absence.
    require(type(listing) is list and len(listing) < 1000
            and all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in listing), OUTCOME_HOLD)
    entries = {row["name"]: row for row in listing}
    require(len(entries) == len(listing), OUTCOME_HOLD)
    return commit["sha"], entries


def closed_source_lease(gh, run, now, day, job, entries, window, requests):
    prefix = f"{run['id']}.{job}"
    claim = archive_lease_receipt(gh, entries.get(prefix + ".claim.json"))
    finish = archive_lease_receipt(gh, entries.get(prefix + ".finish.json"))
    attempt_id = claim.get("attempt_id")
    identity = {"event_day": day, "run_id": str(run["id"]), "job": job, "source_commit": run["head_sha"],
                "attempt_id": attempt_id, "policy": LEASE_POLICY}
    start, end = window
    maximum = claim.get("max_source_requests")
    opened = utc(claim.get("started_at"), now, OUTCOME_HOLD)
    closed = utc(finish.get("finished_at"), now, OUTCOME_HOLD)
    require(claim.get("schema") == f"{LEASE_SCHEMA}_CLAIM_V1" and finish.get("schema") == f"{LEASE_SCHEMA}_FINISH_V1"
            and type(attempt_id) is str and re.fullmatch(r"[0-9a-f]{32}", attempt_id)
            and all(claim.get(key) == finish.get(key) == value for key, value in identity.items())
            and claim.get("general_source_release") is finish.get("general_source_release") is False
            and finish.get("state") in ("COMPLETED", "PARTIAL")
            and type(finish.get("requests_consumed")) is int and finish["requests_consumed"] == requests
            and type(maximum) is int and requests <= maximum <= 300
            and start <= opened <= closed <= end, OUTCOME_HOLD)
    return claim, finish, opened, closed


def require_closed_settlement_lease(gh, run, now, day, evidence, requests):
    _, entries = source_leases(gh, day)
    require(not any(name.startswith(f"{run['id']}.{CAPTURE_JOB}.") for name in entries), OUTCOME_HOLD)
    closed_source_lease(gh, run, now, day, SETTLE_JOB, entries, evidence.settlement_window, requests)


def require_unchanged_provider_stop(gh, head):
    stops = api(gh, f"{REPO_API}/contents/{LEGACY_STOP_ROOT}?ref={head}")
    require(type(stops) is bytes and len(stops) <= 8192, OUTCOME_HOLD)
    try:
        rows = json.loads(stops)
    except (ValueError, UnicodeError):
        raise Hold(OUTCOME_HOLD) from None
    require(type(rows) is list and len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("type") == "file"
            and (rows[0].get("name"), rows[0].get("sha")) == LEGACY_STOP, "HOLD_CAPTURE_PROVIDER_STOP")


def require_calendar_rollover(gh, capture, now, summary, statuses):
    run, started, finished, evidence = capture
    today = now.astimezone(JST).date()
    day = today.isoformat()
    zero_counts = ("registered_races", "new_A_B_sealed", "new_A_B_git_archived",
                   "new_conditioned_A_B_git_archived", "paired_comparable_races")
    require(evidence is None and run["conclusion"] == "success" and run["run_attempt"] == 1 and today.day == 1
            and started.astimezone(JST).date() == finished.astimezone(JST).date() == today
            and summary.get("day_jst") == day and not statuses and summary.get("new_encrypted_originals") == []
            and all(type(summary.get(key)) is int and summary[key] == 0 for key in zero_counts)
            and summary.get("day_inventory_complete") is summary.get("all_prediction_coverage_complete") is False
            and type(summary.get("source_requests")) is int and summary["source_requests"] == 1,
            "HOLD_CAPTURE_STOPPING_STATE")
    diagnostics = summary.get("safe_diagnostics")
    expected = dict(schema="RACE_AI_KEIRIN_RESULT_DIAGNOSTIC_V1", purpose="OFFICIAL_CALENDAR",
                    source_host="keirin.jp", source_path="/sp/raceschedule", method="GET",
                    http_status=200, stage="CONTENT_CHECK", reason="SOURCE_ACCEPTED")
    require(type(diagnostics) is list and len(diagnostics) == 1 and isinstance(diagnostics[0], dict), OUTCOME_HOLD)
    observed = diagnostics[0]
    require(set(observed) == {*expected, "observed_at"} and
            all(observed[key] == value for key, value in expected.items()), OUTCOME_HOLD)
    request_at = utc(observed["observed_at"], now, OUTCOME_HOLD)
    head, entries = source_leases(gh, day)
    claim, finish, opened, closed = closed_source_lease(gh, run, now, day, CAPTURE_JOB, entries,
                                                       (started, finished), 1)
    expires = utc(claim.get("expires_at"), opened + timedelta(minutes=30), OUTCOME_HOLD)
    purpose_counts = finish.get("purpose_counts")
    require(opened <= request_at <= closed <= expires <= opened + timedelta(minutes=30) and
            finish.get("state") == "PARTIAL" and sha(finish.get("claim_commit")) and
            type(purpose_counts) is dict and set(purpose_counts) == {"OFFICIAL_CALENDAR"} and
            type(purpose_counts["OFFICIAL_CALENDAR"]) is int and purpose_counts["OFFICIAL_CALENDAR"] == 1,
            OUTCOME_HOLD)

    require_unchanged_provider_stop(gh, head)


def require_pre_source_recovery(gh, capture, now, head):
    run, started, finished, evidence = capture
    day = now.astimezone(JST).date().isoformat()
    require(started.astimezone(JST).date().isoformat() == finished.astimezone(JST).date().isoformat() == day,
            "HOLD_CAPTURE_JST_DAY_CHANGED_NO_DISPATCH")
    comparison = metadata(gh, f"{REPO_API}/compare/{run['head_sha']}...{head}?per_page=1")
    base, files = comparison.get("merge_base_commit"), comparison.get("files")
    require(comparison.get("status") == "ahead" and isinstance(base, dict) and base.get("sha") == run["head_sha"]
            and type(files) is list and all(isinstance(row, dict) and type(row.get("filename")) is str for row in files)
            and REPAIR_FILES <= {row["filename"] for row in files if row.get("status") == "modified"},
            "HOLD_ARCHIVE_REPAIR_NOT_IN_MAIN")
    summary = safe_job_report(gh, run, now, "receipt", "summary.json", finished, evidence.capture_job_end)
    require(summary.get("provider_denied") is not True, "HOLD_CAPTURE_PROVIDER_STOP")
    sent = ("source_requests", "registered_races", "new_A_B_sealed", "new_A_B_git_archived",
            "new_conditioned_A_B_git_archived", "paired_comparable_races")
    require(summary.get("schema") == CAPTURE_SCHEMA and summary.get("state") == ARCHIVE_TIMEOUT
            and summary.get("day_jst") == day and summary.get("provider_denied") is False
            and summary.get("source_or_forecast_plaintext_exposed") is False
            and summary.get("source_lease_finish_failed", False) is False
            and all(type(summary.get(key)) is int and summary[key] == 0 for key in sent)
            and summary.get("new_encrypted_originals") == [] and summary.get("statuses") == {}, OUTCOME_HOLD)
    settlement = safe_job_report(gh, run, now, "settlement", "summary.json", *evidence.settlement_window)
    requests = settlement.get("source_requests")
    require(settlement.get("provider_denied") is not True
            and settlement.get("state") != "HOLD_OFFICIAL_SP_PROVIDER_STOP", "HOLD_CAPTURE_PROVIDER_STOP")
    require(settlement.get("day_jst") == day and settlement.get("state") == "OFFICIAL_SP_RESULT_POLL_COMPLETE"
            and settlement.get("provider_denied") is settlement.get("source_unavailable") is False
            and settlement.get("source_lease_finish_failed", False) is False
            and settlement.get("no_provider_tick") is False and type(requests) is int and 0 < requests <= 300,
            "HOLD_CAPTURE_STOPPING_STATE")
    require_closed_settlement_lease(gh, run, now, day, evidence, requests)


def require_safe_capture(gh, capture, now):
    run, started, finished, evidence = capture
    summary = safe_job_report(gh, run, now, "receipt", "summary.json", finished,
                              evidence[0] if evidence else None)
    require(summary.get("schema") == CAPTURE_SCHEMA and type(summary.get("provider_denied")) is bool
            and summary.get("source_or_forecast_plaintext_exposed") is False, OUTCOME_HOLD)
    require(summary["provider_denied"] is False, "HOLD_CAPTURE_PROVIDER_STOP")
    statuses = summary.get("statuses")
    require(type(statuses) is dict and all(type(count) is int and count >= 0 for count in statuses.values()),
            OUTCOME_HOLD)
    require(not statuses.get("PROVIDER_STOPPED"), "HOLD_CAPTURE_PROVIDER_STOP")
    require(summary.get("source_lease_finish_failed", False) is False, "HOLD_CAPTURE_STOPPING_STATE")
    if (summary.get("state") == "HOLD_OFFICIAL_DAY_SOURCE_UNAVAILABLE" and
            summary.get("day_source_hold_reason") == CALENDAR_ROLLOVER_REASON):
        require_calendar_rollover(gh, capture, now, summary, statuses)
        return RECENT, True
    require(summary.get("state") in SAFE_CAPTURE_STATES and not statuses.get("SOURCE_UNAVAILABLE"),
            "HOLD_CAPTURE_STOPPING_STATE")
    requests = summary.get("source_requests")
    require(type(requests) is int and 0 < requests <= 300, OUTCOME_HOLD)
    day_text = summary.get("day_jst")
    if day_text is None:
        require(evidence is None, OUTCOME_HOLD)
        return RECENT, False
    try:
        day = date.fromisoformat(day_text)
    except (TypeError, ValueError):
        raise Hold(OUTCOME_HOLD) from None
    # The capture runner takes this date from its JST clock inside the job step.
    today = now.astimezone(JST).date()
    require(day.isoformat() == day_text and started.astimezone(JST).date() <= day
            <= min(finished.astimezone(JST).date(), today), OUTCOME_HOLD)
    if evidence is not None:
        require_publication_failure_proof(gh, run, now, summary, evidence, (started, finished))
    if day == today and statuses.get("SOURCE_CAPTURE_BUDGET_PENDING", 0) > 0:
        return BACKLOG_RECENT, False
    return RECENT, False


def require_private(info, mode, directory=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == mode and (directory or info.st_nlink == 1), LOCAL_HOLD)


@contextmanager
def attempt_lock(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require_private(os.fstat(directory), 0o700, directory=True)
        lock = os.open("dispatch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=directory)
        try:
            require_private(os.fstat(lock), 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Hold("HOLD_LOCAL_WATCHDOG_ACTIVE") from None
            yield directory
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def require_local_clear(directory, now, last_capture_started, delay, *, calendar_rollover=False):
    try:
        descriptor = os.open("last-attempt.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
    except FileNotFoundError:
        return
    with os.fdopen(descriptor, "rb") as receipt:
        require_private(os.fstat(receipt.fileno()), 0o600)
        attempt = decode(receipt.read(1025), 1024, LOCAL_HOLD)
    require(set(attempt) == {"at", "status"} and attempt["status"] in ("unconfirmed", "accepted"), LOCAL_HOLD)
    attempted = utc(attempt["at"], now, LOCAL_HOLD)
    require(attempt["status"] != "unconfirmed" or last_capture_started > attempted,
            "HOLD_PRIOR_DISPATCH_UNCONFIRMED")
    require(not calendar_rollover or attempted.astimezone(JST).date() != now.astimezone(JST).date(),
            "HOLD_CALENDAR_ROLLOVER_ALREADY_ATTEMPTED")
    require(now - attempted > delay, "HOLD_LOCAL_ATTEMPT_RECENT")
    require(last_capture_started > attempted, "HOLD_PRIOR_DISPATCH_OUTCOME_UNVERIFIED")


def save_attempt(folder, directory, now, status):
    temporary = tempfile.NamedTemporaryFile(mode="wb", dir=folder, prefix=".attempt-", delete=False)
    try:
        with temporary:
            os.fchmod(temporary.fileno(), 0o600)
            temporary.write(json.dumps({"at": now.isoformat(), "status": status}).encode() + b"\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(Path(temporary.name).name, "last-attempt.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def supervised_dispatch(gh, report, state_dir, now, capture, workflow_id, head, *, delay, clock,
                        recovery_run_id=None, calendar_rollover=False):
    try:
        with attempt_lock(state_dir) as directory:
            require_local_clear(directory, now, capture[1], delay, calendar_rollover=calendar_rollover)
            require(active_workflow(gh) == workflow_id, "HOLD_WORKFLOW_METADATA")
            require(latest_capture(gh, workflow_id, now, recovery_run_id) == capture,
                    "HOLD_CAPTURE_HISTORY_MOVED_NO_DISPATCH")
            inputs = ("-f", "mode=official-continue")
            if calendar_rollover:
                require(require_safe_capture(gh, capture, now) == (RECENT, True), OUTCOME_HOLD)
                require(latest_capture(gh, workflow_id, now, recovery_run_id) == capture,
                        "HOLD_CAPTURE_HISTORY_MOVED_NO_DISPATCH")
                day = now.astimezone(JST).date().isoformat()
                inputs = ("-f", "mode=official-capture-only", "-f", f"official_capture_head={head}",
                          "-f", f"official_capture_day={day}")
            require_idle(gh, workflow_id)
            require(main_head(gh) == head, "HOLD_MAIN_MOVED_NO_DISPATCH")
            attempted = clock() if clock is not None else now
            require(isinstance(attempted, datetime) and attempted.utcoffset() is not None
                    and attempted >= now, "HOLD_CAPTURE_CLOCK_CHANGED_NO_DISPATCH")
            require((delay == RECENT and recovery_run_id is None and not calendar_rollover)
                    or attempted.astimezone(JST).date() == now.astimezone(JST).date(),
                    "HOLD_CAPTURE_JST_DAY_CHANGED_NO_DISPATCH")
            save_attempt(state_dir, directory, attempted, "unconfirmed")
            report["dispatch_attempted"] = True
            try:
                gh(("workflow", "run", WORKFLOW, "--repo", f"github.com/{REPO}", "--ref", "main", *inputs))
                save_attempt(state_dir, directory, attempted, "accepted")
            except (OSError, subprocess.SubprocessError, Hold):
                raise Hold("HOLD_DISPATCH_UNCONFIRMED") from None
    except OSError:
        raise Hold(LOCAL_HOLD) from None
    return "DISPATCHED_OFFICIAL_CAPTURE_ONLY" if calendar_rollover else "DISPATCHED_OFFICIAL_CONTINUE"


def supervise(gh, *, now, dispatch=False, state_dir=None, clock=None, recovery=None):
    report = {"schema": SCHEMA, "dispatch_attempted": False}
    try:
        repo = metadata(gh, REPO_API)
        require(repo.get("id") == REPO_ID and repo.get("full_name") == REPO
                and repo.get("default_branch") == "main" and repo.get("archived") is False
                and repo.get("disabled") is False, "HOLD_REPOSITORY_IDENTITY")
        head = main_head(gh)
        report["main_sha"] = head
        recovery_run_id = None
        if recovery is not None:
            recovery_run_id, repair_main = recovery
            require(positive_id(recovery_run_id) and head == repair_main, "HOLD_ARCHIVE_REPAIR_NOT_IN_MAIN")
        workflow_id = active_workflow(gh)
        require_idle(gh, workflow_id)
        capture = latest_capture(gh, workflow_id, now, recovery_run_id)
        run, _, finished, evidence = capture
        report.update(last_actual_capture_run_id=run["id"], last_actual_capture_at=finished.isoformat())
        calendar_rollover = False
        if recovery is not None:
            require(run["id"] == recovery_run_id and isinstance(evidence, ArchiveTimeoutEvidence), JOB_HOLD)
            require_pre_source_recovery(gh, capture, now, head)
            report["pre_source_archive_timeout_verified"] = True
            delay = RECENT
        else:
            delay, calendar_rollover = require_safe_capture(gh, capture, now)
            if calendar_rollover:
                report["calendar_rollover_verified"] = True
            if evidence is not None:
                report["publication_only_failure_verified"] = True
        report["recovery_delay_minutes"] = delay // timedelta(minutes=1)
        if now - finished <= delay:
            decision = "SKIP_RECENT_OFFICIAL_SP_CAPTURE"
        elif not dispatch:
            decision = ("WOULD_DISPATCH_OFFICIAL_CAPTURE_ONLY" if calendar_rollover
                        else "WOULD_DISPATCH_OFFICIAL_CONTINUE")
        else:
            if state_dir is None:
                state_dir = Path.home() / "Library/Application Support/RACE-AI/keirin-production-watch/state"
            decision = supervised_dispatch(gh, report, state_dir, now, capture, workflow_id, head,
                                           delay=delay, clock=clock, recovery_run_id=recovery_run_id,
                                           calendar_rollover=calendar_rollover)
    except Hold as exc:
        decision = str(exc)
    except (OSError, subprocess.SubprocessError):
        decision = "HOLD_GITHUB_REQUEST_FAILED"
    report["decision"] = decision
    return report


def track_gorione(gh, *, now, clock, folder, dispatch):
    if __package__:
        from . import keirin_gorione_watch as models
    else:
        # The installed watchdog runs with Python isolated mode and two pinned files.
        spec = importlib.util.spec_from_file_location(
            "keirin_gorione_watch", Path(__file__).with_name("keirin_gorione_watch.py"))
        models = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(models)

    local = now.astimezone(JST)
    today = local.date()
    current = models.decide(gh, day=today.isoformat(), now=now)
    report = {"current": current}
    decision = current
    previous_day = today - timedelta(days=1)
    if current["action"] not in models.MODES and local.hour < 2 and previous_day >= date(2026, 12, 1):
        previous = models.decide(gh, day=previous_day.isoformat(), now=now)
        report["previous"] = previous
        if previous["action"] == models.SCORE:
            decision = previous
    mode = decision["action"]
    if not dispatch or mode not in models.MODES:
        return report

    names = ("dt_r1_blind_base_run", "dt_r1_producer_run", "dt_r1_readback_run")
    required = set(names[:models.MODES.index(mode)])
    try:
        inputs = decision["inputs"]
        key = decision["decision_key"]
        require(decision["workflow"] == models.WORKFLOW and type(key) is str and
                re.fullmatch(r"[a-f0-9]{64}", key) and sha(decision["head_sha"]) and
                inputs.get("mode") == mode and inputs.get("dossier_day") == decision["day_jst"] and
                set(inputs) == required | {"mode", "dossier_day"} and
                all(type(inputs[name]) is str and re.fullmatch(r"[1-9][0-9]{0,17}", inputs[name])
                    for name in required), "HOLD_GORIONE_DECISION_INVALID")
        with attempt_lock(folder) as directory:
            require(main_head(gh) == decision["head_sha"], "HOLD_MAIN_MOVED_NO_DISPATCH")
            require(clock().astimezone(JST).date() == today, "HOLD_GORIONE_JST_DAY_CHANGED")
            name = key + ".json"
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            except FileExistsError:
                raise Hold("HOLD_GORIONE_ATTEMPT_RECORDED") from None
            with os.fdopen(fd, "w", encoding="utf-8") as marker:
                json.dump({"attempted_at": clock().isoformat(), "inputs": inputs}, marker)
                marker.flush()
                os.fsync(marker.fileno())
            os.fsync(directory)
            command = ["workflow", "run", decision["workflow"], "--repo", f"github.com/{REPO}", "--ref", "main"]
            for key, value in inputs.items():
                command.extend(("-f", f"{key}={value}"))
            gh(tuple(command))
            report["dispatch"] = "REQUESTED"
    except Hold as exc:
        report["dispatch"] = str(exc)
    except (KeyError, OSError, subprocess.SubprocessError, TypeError):
        report["dispatch"] = "HOLD_GORIONE_DISPATCH_UNCONFIRMED"
    return report


def hosted_shadow(gh, *, now, environ):
    """Preview both watchdog decisions on protected main with repository GETs only."""
    reads = {"json": 0, "artifact_zips": 0, "raw_contents": 0}
    report = {"schema": HOSTED_SCHEMA, "state": "HOLD_HOSTED_RUNTIME",
              "dispatch_attempted": False, "github_reads": reads}
    expected = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": REPO,
                "GITHUB_REPOSITORY_ID": str(REPO_ID), "GITHUB_REF": "refs/heads/main",
                "GITHUB_REF_PROTECTED": "true", "GITHUB_WORKFLOW_REF": HOSTED_WORKFLOW_REF}
    head = environ.get("GITHUB_SHA")
    if (any(environ.get(name) != value for name, value in expected.items()) or not sha(head)
            or environ.get("GITHUB_EVENT_NAME") not in ("schedule", "push") or not environ.get("GH_TOKEN")):
        return report

    def read_repo(args):
        prefix = ("api", "--hostname", "github.com")
        raw_header = ("-H", "Accept: application/vnd.github.raw+json")
        require(args[:-1] in (prefix, prefix + raw_header), "HOLD_HOSTED_NON_READ_REQUEST")
        endpoint = args[-1]
        path = unquote(endpoint.partition("?")[0])
        require((path == REPO_API or path.startswith(REPO_API + "/"))
                and not {".", ".."}.intersection(path.split("/")), "HOLD_HOSTED_NON_READ_REQUEST")
        packet = gh(args)
        kind = ("artifact_zips" if path.startswith(REPO_API + "/actions/artifacts/") and path.endswith("/zip")
                else "raw_contents" if args[:-1] == prefix + raw_header else "json")
        reads[kind] += 1
        return packet

    try:
        official = supervise(read_repo, now=now)
        require("main_sha" in official, official["decision"])
        require(official["main_sha"] == head, "HOLD_MAIN_MOVED_NO_DISPATCH")
        models = track_gorione(read_repo, now=now, clock=None, folder=None, dispatch=False)
        require(main_head(read_repo) == head, "HOLD_MAIN_MOVED_NO_DISPATCH")
        report.update(state="OBSERVED", main_sha=head, official_sp=official,
                      gorione={label: {key: decision[key] for key in ("day_jst", "action", "reason")
                                      if key in decision} for label, decision in models.items()})
    except Hold as exc:
        report["state"] = str(exc)
    except (OSError, subprocess.SubprocessError):
        report["state"] = "HOLD_GITHUB_REQUEST_FAILED"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--dispatch", action="store_true",
                        help="Allow a verified official capture workflow dispatch")
    parser.add_argument("--track-gorione", action="store_true",
                        help="Check the official model pair after the existing official capture check")
    parser.add_argument("--hosted-shadow", action="store_true",
                        help="Preview both watchdog decisions in the protected GitHub-hosted job")
    parser.add_argument("--recover-archive-timeout", nargs=2, metavar=("FAILED_RUN_ID", "REPAIRED_MAIN_SHA"),
                        help="Verify one pre-source archive timeout on an explicitly selected repaired main")
    args = parser.parse_args(argv)
    if args.hosted_shadow:
        if args.dispatch or args.track_gorione or args.recover_archive_timeout:
            parser.error("--hosted-shadow runs both read-only checks without other modes")
        report = hosted_shadow(call_gh, now=datetime.now(timezone.utc), environ=os.environ)
        print(json.dumps(report, sort_keys=True))
        return 0 if report["state"] == "OBSERVED" else 2
    recovery = None
    if args.recover_archive_timeout:
        run_id, head = args.recover_archive_timeout
        if re.fullmatch(r"[1-9][0-9]{0,17}", run_id) is None or not sha(head):
            parser.error("--recover-archive-timeout requires a GitHub run ID and full commit SHA")
        recovery = (int(run_id), head)

    def clock():
        return datetime.now(timezone.utc)

    report = supervise(call_gh, now=clock(), dispatch=args.dispatch, clock=clock, recovery=recovery)
    if args.track_gorione and recovery is None:
        model_state = Path.home() / "Library/Application Support/RACE-AI/keirin-production-watch/state/gorione"
        report["gorione"] = track_gorione(call_gh, now=clock(), clock=clock,
                                          folder=model_state, dispatch=args.dispatch)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
