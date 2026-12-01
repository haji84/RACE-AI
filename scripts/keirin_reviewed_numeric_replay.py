"""Seal and independently reproduce the six approved KEIRIN numeric observations."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from race_ai import keirin_official_run_history as codec


SCHEMA = "RACE_AI_KEIRIN_REVIEWED_NUMERIC_REPLAY_V1"
DAY = "2026-12-01"
BEFORE = "2026-11-26"
OBSERVATIONS = 6
DATASET_SHA = "8472bc0d0f863ff29f362d2b83eaf34f707b88afbefe6904b38db2ac5fb40ab3"
PROJECTED_SHA = "8f36e9aa657330fb4e60f21a42f688604ff0752d664b3629a18c5e5a231a24d7"
PROFILE_SHA = "25b45e5add912a01abc9a8df39282e6d80b92ebe1b9ff9bcb1e0dd30c3fe1503"
SCORES_SHA = "33f957273ca5b8182f3488840f315976204d9b9741226abf12f4ef4f04ec5a15"
APPROVAL_SHA = "a9e2efc6211da0376b7626e8e32487d00fd303374076df371d501b7bb15998a0"
REVIEW_SHA = "13076fa096caef762dc52cd889307d87c5fd8618fb89b45dd19e1fa27f829ac3"
ENGINE_COMMIT = "60fa772f788bee3c51e7c86269a494961c9b2515"
LEARNER = "keirin_video_rider_learning.py"
ENGINE_FILES = {
    LEARNER: "451323f9ba94c3e57d091ffda5b7e0474046257207538b42a2547c06984d9677",
    "keirin_rider_profile_history.py": "91140b3835cfa67760839774316a3a849580b9bf5a62a9da2183646c44edd4b8",
}
OWNER_PUBLIC = (Path(__file__).resolve().parents[1] /
                "docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem")
REVIEW_FIELDS = ("race_id", "race_date", "car", "rider_id", "task", "scope", "window_level", "value")


class ReplayHold(ValueError):
    """A fixed, public-safe failure classification."""


def require(condition, reason):
    if not condition:
        raise ReplayHold(reason)


def canonical(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(item):
    return sha256(canonical(item)).hexdigest()


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def reference():
    return dict(schema=SCHEMA, day_jst=DAY, source_dataset_sha256=DATASET_SHA,
                profile_sha256=PROFILE_SHA, scores_sha256=SCORES_SHA,
                reviewed_observations=OBSERVATIONS, reviewed_races=1, before_jst_exclusive=BEFORE,
                engine_commit=ENGINE_COMMIT, projected_input_sha256=PROJECTED_SHA,
                source_approval_sha256=APPROVAL_SHA, independent_review_sha256=REVIEW_SHA)


def project_inputs(census, reviewed):
    return {
        "census": [
            dict(race_id=row["race_id"], race_date=row["race_date"],
                 riders=[dict(car=rider["car"], rider_id=rider["rider_id"]) for rider in row["riders"]])
            for row in census
        ],
        "reviewed": [
            {key: row[key] for key in (*REVIEW_FIELDS, "target_car", "target_rider_id") if key in row}
            for row in reviewed
        ],
    }


def make_payload(inputs, *, media_sha):
    return dict(schema=SCHEMA, day_jst=DAY, safe_report=reference(),
                derivative_media_sha256=media_sha, inputs=inputs)


def validate_payload(payload):
    require(set(payload) == {"schema", "day_jst", "safe_report", "derivative_media_sha256", "inputs"}
            and payload["schema"] == SCHEMA and payload["day_jst"] == DAY
            and payload["safe_report"] == reference(), "HOLD_REVIEWED_NUMERIC_REFERENCE")
    inputs = payload["inputs"]
    require(set(inputs) == {"census", "reviewed"} and is_sha(payload["derivative_media_sha256"])
            and inputs == project_inputs(inputs["census"], inputs["reviewed"])
            and digest(inputs) == PROJECTED_SHA, "HOLD_REVIEWED_NUMERIC_INPUT")
    return inputs


def read_local_input(state_dir, source_approval):
    # The pinned decision permits private training and retention for this exact race.
    approval_bytes = source_approval.read_bytes()
    require(sha256(approval_bytes).hexdigest() == APPROVAL_SHA, "HOLD_REVIEWED_NUMERIC_APPROVAL")
    decision = json.loads(approval_bytes)
    require({"private_model_training", "private_retention"} <= set(decision["allowed_uses"]),
            "HOLD_REVIEWED_NUMERIC_APPROVAL")
    database = state_dir.resolve() / "corpus.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        reviewed = [json.loads(row) for (row,) in db.execute(
            "SELECT entry FROM eligible_review WHERE known=1 ORDER BY race,car,task,scope,level")]
        races = {row["race_id"] for row in reviewed}
        require(len(reviewed) == OBSERVATIONS and len(races) == 1 and races <= set(decision["race_ids"]),
                "HOLD_REVIEWED_NUMERIC_APPROVAL")
        race, = races
        race_metadata = db.execute("SELECT day FROM race WHERE id=?", (race,)).fetchone()
        require(race_metadata is not None, "HOLD_REVIEWED_NUMERIC_INPUT")
        day, = race_metadata
        census = [dict(race_id=race, race_date=day,
                       riders=[dict(car=car, rider_id=rider) for car, rider in db.execute(
                           "SELECT car,rider FROM starter WHERE race=? ORDER BY car", (race,))])]
        media = {(row["source_ref"], row["media_sha256"]) for row in reviewed}
        require(len(media) == 1, "HOLD_REVIEWED_NUMERIC_APPROVAL")
        source, media_sha = next(iter(media))
        parsed = urlsplit(source)
        require(parsed.scheme == "https" and parsed.hostname == decision["source_host"] and is_sha(media_sha)
                and db.execute("SELECT 1 FROM media WHERE race=? AND source=? AND fingerprint=? AND kind='clip'",
                               (race, source, media_sha)).fetchone() == (1,), "HOLD_REVIEWED_NUMERIC_APPROVAL")
    original = sha256(b"KEIRIN_MAC_TRAINING_DATASET_V1")
    for rows in (census, reviewed):
        original.update(b"\n")
        for row in rows:
            original.update(canonical(row) + b"\n")
    require(original.hexdigest() == DATASET_SHA, "HOLD_REVIEWED_NUMERIC_INPUT")
    return make_payload(project_inputs(census, reviewed), media_sha=media_sha)


def reproduce(payload, engine_root):
    inputs = validate_payload(payload)
    # An isolated directory permits exact code and inputs to be used without the Mac runtime.
    with TemporaryDirectory(prefix="keirin-reviewed-numeric-") as folder:
        work = Path(folder)
        scripts = work / "scripts"
        scripts.mkdir(mode=0o700)
        (scripts / "__init__.py").touch()
        for name, expected in ENGINE_FILES.items():
            raw = (engine_root / "scripts" / name).read_bytes()
            require(sha256(raw).hexdigest() == expected, "HOLD_REVIEWED_NUMERIC_ENGINE")
            (scripts / name).write_bytes(raw)
        for key, rows in inputs.items():
            (work / (key + ".jsonl")).write_bytes(b"".join(canonical(row) + b"\n" for row in rows))
        run = subprocess.run(
            [sys.executable, "-m", "scripts." + LEARNER.removesuffix(".py"),
             "--census", "census.jsonl", "--reviewed", "reviewed.jsonl", "--before", BEFORE,
             "--profiles", "profiles.jsonl", "--report", "scores.json"],
            cwd=work, env={"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
        require(run.returncode == 0, "HOLD_REVIEWED_NUMERIC_LEARNER")
        require(sha256((work / "profiles.jsonl").read_bytes()).hexdigest() == PROFILE_SHA
                and sha256((work / "scores.json").read_bytes()).hexdigest() == SCORES_SHA,
                "HOLD_REVIEWED_NUMERIC_OUTPUT_SHA")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack")
    verify = commands.add_parser("verify")
    for command in (pack, verify):
        command.add_argument("--engine-root", type=Path, required=True)
    for name in ("state-dir", "source-approval", "output"):
        pack.add_argument("--" + name, type=Path, required=True)
    verify.add_argument("--ciphertext", type=Path, required=True)
    verify.add_argument("--cipher-sha256", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == "pack":
            payload = read_local_input(args.state_dir, args.source_approval)
            reproduce(payload, args.engine_root)
            cipher = codec.seal_evidence(payload, OWNER_PUBLIC.read_bytes(), DAY,
                                         datetime.now(timezone.utc).isoformat())
            with args.output.open("xb") as output:
                output.write(cipher)
            state = "REVIEWED_NUMERIC_REPLAY_SEALED"
        else:
            with args.ciphertext.open("rb") as envelope:
                cipher = envelope.read(codec.MAX_CIPHER_BYTES + 1)
            require(is_sha(args.cipher_sha256) and sha256(cipher).hexdigest() == args.cipher_sha256,
                    "HOLD_REVIEWED_NUMERIC_CIPHER_SHA")
            payload = codec.decrypt_evidence(cipher, os.environ.pop("RACE_AI_KEIRIN_PRIVATE_RSA_PEM", "").encode())
            reproduce(payload, args.engine_root)
            state = "REVIEWED_NUMERIC_REPLAY_REPRODUCED"
        report = dict(reference(), state=state, cipher_sha256=sha256(cipher).hexdigest(),
                      provider_source_requests=0, production_promoted=False)
    except ReplayHold as error:
        report = dict(schema=SCHEMA, state=str(error))
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError):
        report = dict(schema=SCHEMA, state="HOLD_REVIEWED_NUMERIC_REPLAY")
    print(json.dumps(report, sort_keys=True))
    return 0 if report["state"] in ("REVIEWED_NUMERIC_REPLAY_SEALED", "REVIEWED_NUMERIC_REPLAY_REPRODUCED") else 2


if __name__ == "__main__":
    raise SystemExit(main())
