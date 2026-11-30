"""Compare authenticated official KEIRIN inventory to the saved public reference."""
import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from race_ai import keirin_day_inventory_coverage as coverage
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_public_forecasts as public
from scripts import keirin_official_nationwide_continuation as continuation


SCHEMA = 'DT_R1_OFFICIAL_REGISTRY_COVERAGE_AUDIT_V1'
BLIND_DAY = '2026-11-30'
BLIND_DAY_REFERENCE = 'e985a295c430a2aeae0fd161ea15c6cff4340c04'
BLIND_DAY_ARCHIVES = {
    'pre_forecast': '87072c37551bc297bab7986b55a0b8273486a81c',
    'late_refresh': 'fdb90053a879173a5c5eef558b3d6262bc552551',
}


def run(*, repo, private_root, owner_public_pem, owner_private_pem, day, now=continuation.now_utc):
    _, root, day, _, revision = continuation._runtime(repo=repo, private_root=private_root,
        owner_public_pem=owner_public_pem, owner_private_pem=owner_private_pem, day=day,
        clock=now, mode='study')
    audit = dict(schema=SCHEMA, day_jst=day, reader_code_commit=revision,
        reader_run_id=os.environ['GITHUB_RUN_ID'], provider_source_requests=0, target_result_reads=0,
        new_forecasts=0, state_writes=0, production_promoted=False)
    with TemporaryDirectory(prefix='dt-r1-inventory-audit-', dir=root) as work:
        archive._cmd(work, 'init', '--quiet', '--template=')
        archive._cmd(work, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(work, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(work, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        display = public.PublicForecastGit(work)
        ref_head = BLIND_DAY_REFERENCE if day == BLIND_DAY else display.head()
        if ref_head is None:
            return dict(audit, state='HOLD_REFERENCE_BRANCH_UNAVAILABLE')
        archive.need(archive.COMMIT.fullmatch(ref_head), 'COVERAGE_REFERENCE_SHA')
        archive._cmd(work, 'fetch', '--quiet', '--no-tags', '--depth=1', '--filter=blob:none', 'origin', ref_head)
        audit['public_reference_commit'] = ref_head
        raw = display.read_previous(ref_head, f'references/{day}.json')
        if raw is None:
            return dict(audit, state='HOLD_DATED_REFERENCE_UNAVAILABLE')
        reference = public.checked_reference(public._json(raw))
        archive.need(reference['day'] == day and public.when(reference['published_at']) <= now(),
                     'COVERAGE_REFERENCE_DAY_OR_CLOCK')
        if not reference['races']:
            return dict(audit, state='HOLD_DATED_REFERENCE_UNAVAILABLE')
        official_head = records.fetch_partial_head(work, with_ancestry=True)
        pins = BLIND_DAY_ARCHIVES if day == BLIND_DAY else {'current': official_head}
        snapshots = {}
        for name, pin in pins.items():
            records._check_archive_commit(work, pin)
            store = records.RecordStore(work, day, index_commit=pin, reuse_owner_key=True)
            meta = store.index['registry']
            if meta is None:
                snapshots[name] = dict(state='HOLD_OFFICIAL_REGISTRY_UNAVAILABLE', official_archive_commit=pin)
                continue
            payload = store.read(meta, owner_private_pem)
            measured = coverage.compare_saved_inventory(payload, reference)
            snapshots[name] = dict(measured, official_archive_commit=pin,
                                   official_registry_producer_run_id=meta['producer_run_id'])
    return dict(audit, state='OFFICIAL_REGISTRY_REFERENCE_COMPARED' if all(
        row.get('official_registered_races') is not None for row in snapshots.values()) else 'HOLD_OFFICIAL_REGISTRY_UNAVAILABLE',
        snapshots=snapshots)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for path in ('repo', 'private-root', 'owner-public-pem'):
        parser.add_argument('--' + path, type=Path, required=True)
    parser.add_argument('--day', required=True)
    args = parser.parse_args(argv)
    private = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
    try:
        report = run(**vars(args), owner_private_pem=private)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError):
        print(json.dumps(dict(schema=SCHEMA, state='HOLD_COVERAGE_ARCHIVES_UNVERIFIED', production_promoted=False)))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
