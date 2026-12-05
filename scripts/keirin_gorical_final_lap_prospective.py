"""Run and attest the owner-encrypted prospective GORICAL clock study."""

import argparse
import json
import os
from pathlib import Path
import sys

from race_ai.gorical import final_lap_prospective as study
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from scripts.keirin_capture_official_form_history import _private_directory
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('produce', 'readback', 'attest'))
    parser.add_argument('--study', choices=('final-lap', 'matchup'), default='final-lap')
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--race-day', required=True)
    parser.add_argument('--origin-sha', required=True)
    parser.add_argument('--slots', required=True)
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-run-id')
    parser.add_argument('--attempt', type=int, default=1)
    parser.add_argument('--expected-code')
    parser.add_argument('--append', action='store_true')
    parser.add_argument('--joint-finish-interval', action='store_true')
    args = parser.parse_args(argv)
    if args.joint_finish_interval and args.study != 'final-lap':
        parser.error('joint finish intervals require the final-lap study')
    if args.study == 'matchup' and args.append:
        parser.error('matchup is a read-only server attestation')
    if args.operation == 'attest' and not (args.expected_code and args.source_run_id):
        parser.error('--expected-code and --source-run-id are required to attest')
    if args.operation != 'attest' and (args.append or args.expected_code or args.source_run_id):
        parser.error('server attestation arguments are only valid with attest')
    if args.operation == 'readback' and args.input is None:
        parser.error('--input is required for readback')

    try:
        selection = study.checked_selection(args.race_day, args.origin_sha, args.slots)
        mode = study
        study_options = {'include_joint_finish': True} if args.joint_finish_interval else {}
        if args.study == 'matchup':
            from race_ai.gorical import matchup_prospective

            mode = matchup_prospective
            mode.check_slot_budget(selection)
        output = _private_directory(args.output)
        if args.operation == 'attest':
            run = study.checked_run(args.source_run_id, args.attempt, args.expected_code)
            packets = GitHubEvidenceClient().read_run_bundle(run['run_id'], policy=mode.attempt_policy(run['attempt']),
                                                            attempt=run['attempt'])
            report = mode.verify_completed_run(packets, selection, run)
            if args.joint_finish_interval:
                study._require(report.get('joint_finish_interval_cases') == len(selection['slots']),
                               'JOINT_FINISH_INTERVAL_MODE')
            if args.append:
                report.update(study.append_verified_study(args.repo, study.retain_server_packets(packets, report)))
            study._write(output / 'attestation.json', study.json_bytes(report))
        else:
            run = study.trusted_run(args.repo, args.operation, os.environ)
            owner = os.environ.get('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            study._require(owner, 'OWNER_KEY_REQUIRED')
            if args.operation == 'produce':
                report = mode.produce(args.repo, selection, run, output, owner, (args.repo / OWNER_PUBLIC_KEY).read_bytes(),
                                      **study_options)
            else:
                report = mode.readback(args.repo, selection, run, args.input, output, owner, **study_options)
    except study.FinalLapStudyError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        # A traceback from a decrypted source can contain private text.
        label = 'PROSPECTIVE_MATCHUP' if args.study == 'matchup' else 'FINAL_LAP'
        print(f'GORICAL_{label}_HELD_{type(error).__name__}', file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
