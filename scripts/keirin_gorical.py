"""Run GORICAL research and emit only aggregate evidence."""

import argparse
import json
import os
from pathlib import Path
import sys


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    simulation = argparse.ArgumentParser(add_help=False)
    simulation.add_argument('--trials', default=1000, type=int)
    simulation.add_argument('--max-trials', type=int)
    simulation.add_argument('--tolerance', type=float)
    replay = commands.add_parser('replay', parents=[simulation],
                                 help='Chronological evaluation of the pinned secondary archive.')
    replay.add_argument('--archive', action='append', type=Path, required=True)
    replay.add_argument('--first', required=True, help='First evaluation day (JST, YYYY-MM-DD).')
    replay.add_argument('--last', required=True, help='Last evaluation day (JST, YYYY-MM-DD).')
    official = commands.add_parser('official-replay', parents=[simulation],
                                   help='Replay a pinned official day using the existing protected owner key.')
    official.add_argument('--repo', type=Path, required=True)
    official.add_argument('--day', required=True)
    official.add_argument('--index-commit', required=True)
    official.add_argument('--count', default=12, type=int)
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    from race_ai.gorical.model import SimulationConfig, predict

    try:
        config = SimulationConfig(trials=args.trials,
            max_trials=args.trials if args.max_trials is None else args.max_trials, tolerance=args.tolerance)
        if args.command == 'official-replay':
            from race_ai.gorical.official import run_official_replay

            private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
            report = run_official_replay(repo=args.repo, day=args.day, index_commit=args.index_commit,
                private_pem=private, count=args.count, predict=predict, config=config)
        else:
            from race_ai.gorical.replay import run_replay

            report = run_replay(args.archive, first=args.first, last=args.last, predict=predict, config=config)
    except (ImportError, KeyError, OSError, ValueError, OverflowError) as error:
        # Exceptions from the archive or model must not expose per-race material.
        print(json.dumps(dict(state='GORICAL_RUN_HELD', error_type=type(error).__name__)), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return 0 if report['scores'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
