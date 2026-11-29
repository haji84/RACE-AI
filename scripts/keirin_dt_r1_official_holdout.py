"""Run the fixed DT-R1 official retrospective study in the existing owner job."""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1 import official_holdout_study
from scripts import keirin_dt_r1_future_shadow as shadow
from scripts import keirin_official_nationwide_continuation as continuation


def _progress(stage, day, outcome):
    print(json.dumps(dict(stage=stage, day=day, outcome=outcome)), file=sys.stderr, flush=True)


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day=None, earlier_batch=False, winner_residual=False,
        back_form_residual=False, opponent_form_residual=False, now=continuation.now_utc):
    if back_form_residual and (day is not None or earlier_batch or winner_residual):
        raise ValueError('BACK_FORM_STUDY_OWNS_FIXED_DAYS')
    if opponent_form_residual and (day is not None or earlier_batch or winner_residual or back_form_residual):
        raise ValueError('OPPONENT_FORM_STUDY_OWNS_FIXED_DAYS')
    repo, root, _, _, commit = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem,
        day=None, clock=now, mode='study')
    trained, _ = shadow.load_frozen(repo)
    residual = official_holdout_study.load_residual_candidate(repo, trained) if winner_residual else None
    with TemporaryDirectory(prefix='dt-r1-official-holdout-', dir=root) as folder:
        work = Path(folder)
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        tip = records.fetch_partial_head(work, with_ancestry=True)
        if back_form_residual or opponent_form_residual:
            if opponent_form_residual:
                from research.chatgpt_dt_r1 import official_opponent_training_study as study
            else:
                from research.chatgpt_dt_r1 import official_back_training_study as study

            status, _ = archive._cmd(work, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                     study.SOURCE_PIN, tip, okay=True)
            if status != 0:
                reason = ('OPPONENT_FORM_STUDY_SOURCE_PIN_UNVERIFIED' if opponent_form_residual
                          else 'BACK_FORM_STUDY_SOURCE_PIN_UNVERIFIED')
                raise ValueError(reason)
            report = study.replay_official(work, private=owner_private_pem, trained=trained,
                                           client=GitHubEvidenceClient(), now=now, progress=_progress)
        else:
            report = official_holdout_study.run_holdout(work, owner_private_pem=owner_private_pem,
                trained=trained, client=GitHubEvidenceClient(), now=now, day=day, earlier_batch=earlier_batch,
                progress=_progress, residual_context=residual)
    return dict(report, reader_code_commit=commit, reader_run_id=os.environ['GITHUB_RUN_ID'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--owner-public-pem', type=Path, required=True)
    cohort = parser.add_mutually_exclusive_group()
    cohort.add_argument('--day')
    cohort.add_argument('--earlier-batch', action='store_true', help='Run the fixed November 23–26 batch.')
    cohort.add_argument('--winner-residual', action='store_true', help='Run the fixed November 21–22 winner comparison.')
    cohort.add_argument('--back-form-residual', action='store_true', help='Fit the official back-form residual study.')
    cohort.add_argument('--opponent-form-residual', action='store_true', help='Compare opponent-adjusted and plain form.')
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except Exception:
        state, scope = 'HOLD_DT_R1_OFFICIAL_HOLDOUT_UNVERIFIED', 'RETROSPECTIVE_OFFICIAL_HOLDOUT'
        if args.back_form_residual:
            state, scope = 'HOLD_DT_R1_OFFICIAL_BACK_FORM_STUDY_UNVERIFIED', 'REUSED_OFFICIAL_DEVELOPMENT_T15_REPLAY'
        if args.opponent_form_residual:
            state, scope = 'HOLD_DT_R1_OFFICIAL_OPPONENT_STUDY_UNVERIFIED', 'REUSED_OFFICIAL_DEVELOPMENT_T15_REPLAY'
        print(json.dumps({'state': state, 'scope': scope, 'production_promoted': False}))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report['state'] in ('OFFICIAL_HOLDOUT_SCORED', 'DT_R1_OFFICIAL_PRIOR_B_STUDY_SCORED',
                                    'DT_R1_OFFICIAL_OPPONENT_FORM_STUDY_SCORED') else 2


if __name__ == '__main__':
    raise SystemExit(main())
