"""Measure whether a registered future cohort has eligible prior venue history."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from subprocess import SubprocessError
import sys

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .certified_history_future import (_DATED_TARGET_ARCHIVE, _dated_venue_history, _now, _read_scope,
                                       _require_before)
from .certified_rider_learning import _training_arms
from .official import _read_official_target, official_race
from .retained_mens_rider_venue import ARCHIVE_PIN, FIT_FREEZE, MENS_CLASSES, _fit_case
from .venue_affinity_split import _training_index


SCHEMA = 'GORICAL_PROSPECTIVE_VENUE_HISTORY_SUPPORT_V1'
WORKFLOW = '.github/workflows/keirin-gorical-rider-training-admission.yml'
HISTORY_DAYS = ('2026-11-21', '2026-11-22', '2026-11-23', '2026-11-28', '2026-11-29')
HISTORY_MANIFEST_SHA256 = '8c9a92bb7e823d2a975f7a38968b5b82c3b999adc1d98492ac617752796e874e'
HISTORY_CANDIDATES = 37
_CASE_ERRORS = (KeyError, TypeError, ValueError, OverflowError)


def _qualified_history(repo, private_pem, venue, deadline):
    priors, manifest = [], {}
    for day in HISTORY_DAYS:
        store = records.RecordStore(repo, day, index_commit=ARCHIVE_PIN, reuse_owner_key=True)
        training = _training_index(store.index)
        manifest[day] = []
        for race, revisions in training['results'].items():
            if race[8:10] != venue:
                continue
            original = training['originals'][race]
            manifest[day].append([race, original['evidence_sha256'], [row['evidence_sha256'] for row in revisions]])
            priors.append((store, original, revisions))
    if len(priors) != HISTORY_CANDIDATES or digest(manifest) != HISTORY_MANIFEST_SHA256:
        raise ValueError('GORICAL_VENUE_SUPPORT_HISTORY_MANIFEST')
    reader = OfficialHistory(priors[0][0], private_pem, include_back=True)
    reader._prefetch(priors, FIT_FREEZE)
    admitted, held = [], Counter()
    for store, original, revisions in priors:
        _require_before(_now(), deadline)
        reason, case = _fit_case(reader, store, original, revisions, private_pem)
        if case is None:
            held[reason] += 1
        elif case[-1] is None:
            held['strict_history_held_races'] += 1
        else:
            admitted.append(case[-1])
    return admitted, dict(sorted(held.items()))


def _card_support(plan, card, qualified):
    histories, used = _training_arms(card, (), qualified, plan['day'])
    _, dated = _dated_venue_history(plan, card, histories['with_certified'])
    return len(used), dated


def run_screen(repo, target_pin, private_pem):
    now = _now()
    if target_pin != _DATED_TARGET_ARCHIVE or not private_pem:
        raise ValueError('GORICAL_VENUE_SUPPORT_SCOPE')
    plan, registration, store, selected, deadline = _read_scope(repo, target_pin)
    _require_before(now, deadline)
    if now < clock(plan['input_at']):
        raise ValueError('GORICAL_VENUE_SUPPORT_INPUT_CLOCK')
    qualified, prior_holds = _qualified_history(repo, private_pem, plan['venue_code'], deadline)
    client, cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()
    counts = Counter(historical_candidates=HISTORY_CANDIDATES, historical_admitted=len(qualified),
                     target_registered=len(selected), target_authenticated=0, target_held=0,
                     targets_with_same_venue_history=0, targets_with_dated_venue_history=0,
                     targets_with_undated_history_only=0)
    records.prefetch_original_sources(store, selected)
    for race, frozen in selected.items():
        _require_before(_now(), deadline)
        try:
            meta, _, _, target = _read_official_target(
                store, race, private_pem=private_pem, client=client, cache=cache, at=plan['input_at'])
            if meta != frozen or target['race_class'] not in MENS_CLASSES:
                raise ValueError('GORICAL_VENUE_SUPPORT_TARGET')
            card = official_race(target, plan['input_at'], venues=venues)
        except archive.GitCipherArchiveError:
            raise
        except _CASE_ERRORS:
            counts['target_held'] += 1
            continue
        prior, dated = _card_support(plan, card, qualified)
        counts['target_authenticated'] += 1
        counts['targets_with_same_venue_history'] += bool(prior)
        counts['targets_with_dated_venue_history'] += bool(dated)
        counts['targets_with_undated_history_only'] += bool(prior and not dated)
    completed = _now()
    _require_before(completed, deadline)
    report = dict(schema=SCHEMA, data_scope='OFFICIAL_PRIOR_RESULTS_AND_FUTURE_CARDS_ONLY',
                  target_archive_commit=target_pin, target_registration_sha256=registration,
                  history_archive_commit=ARCHIVE_PIN, history_manifest_sha256=HISTORY_MANIFEST_SHA256,
                  admitted_history_sha256=digest(qualified), history_holds=prior_holds,
                  input_cutoff=plan['input_at'], screen_completed_at=completed.isoformat(),
                  deadline=deadline.isoformat(), counts=dict(counts), model_fit_attempts=0,
                  future_outcomes_read=0)
    return dict(report, evidence_sha256=digest(report))


def main(argv=None):
    from scripts.keirin_gorical import _require_protected_replay

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--index-commit', required=True)
    args = parser.parse_args(argv)
    try:
        _require_protected_replay(args.repo, 'certified-rider-learning', WORKFLOW, 'GORICAL_VENUE_SUPPORT')
        report = run_screen(args.repo, args.index_commit, os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'].encode())
    except (*_CASE_ERRORS, OSError, SubprocessError) as error:
        print(f'GORICAL_VENUE_SUPPORT_HELD {type(error).__name__}', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
