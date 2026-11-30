"""Guard the read-only official day coverage entry point."""
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from scripts import keirin_dt_r1_coverage_audit as audit


class OfficialCoverageAuditTests(unittest.TestCase):
    def test_reads_only_the_pinned_registries_and_dated_reference(self):
        day = audit.BLIND_DAY
        metadata = {'producer_run_id': '123', 'kind': 'registry'}
        stores = [Mock(index={'registry': metadata, 'results': {'unused': object()}}) for _ in range(2)]
        race = dict(race_id=day.replace('-', '') + '2401', saved_at=f'{day}T01:40:00+09:00',
                    cutoff_at=f'{day}T10:30:00+09:00', a=[[1, 2, 3]], b=[[2, 1, 3]])
        body = dict(schema=audit.public.REFERENCE_SCHEMA, day=day, published_at=f'{day}T01:50:00+09:00', races=[race])
        now = lambda: datetime.fromisoformat(f'{day}T23:00:00+09:00')
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '111'}),
                  patch.object(audit.continuation, '_runtime', return_value=(root, root, day, b'', 'a' * 40)),
                  patch.object(audit.archive, '_cmd'),
                  patch.object(audit.public, 'PublicForecastGit') as display,
                  patch.object(audit.records, 'fetch_partial_head', return_value='b' * 40),
                  patch.object(audit.records, '_check_archive_commit') as lineage,
                  patch.object(audit.records, 'RecordStore', side_effect=stores) as record_store,
                  patch.object(audit.coverage, 'compare_saved_inventory',
                               return_value={'official_registered_races': 35}) as compare):
                display.return_value.read_previous.return_value = json.dumps(body).encode()
                report = audit.run(repo=root, private_root=root, owner_public_pem=None, owner_private_pem=b'',
                                   day=day, now=now)
            display.return_value.head.assert_not_called()
            display.return_value.read_previous.assert_called_once_with(audit.BLIND_DAY_REFERENCE,
                                                                       f'references/{day}.json')
            self.assertEqual([args.args[1] for args in lineage.call_args_list], list(audit.BLIND_DAY_ARCHIVES.values()))
            self.assertEqual([args.kwargs['index_commit'] for args in record_store.call_args_list],
                             list(audit.BLIND_DAY_ARCHIVES.values()))
            for store in stores:
                store.read.assert_called_once_with(metadata, b'')
            self.assertEqual(compare.call_args_list, [call(store.read.return_value, body) for store in stores])
            self.assertEqual(report['state'], 'OFFICIAL_REGISTRY_REFERENCE_COMPARED')
            self.assertEqual(report['target_result_reads'], 0)

    def test_unavailable_reference_holds_before_opening_the_official_archive(self):
        day = '2026-12-01'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '111'}),
                  patch.object(audit.continuation, '_runtime', return_value=(root, root, day, b'', 'a' * 40)),
                  patch.object(audit.archive, '_cmd'),
                  patch.object(audit.public, 'PublicForecastGit') as display,
                  patch.object(audit.records, 'fetch_partial_head') as fetch):
                display.return_value.head.return_value = 'b' * 40
                display.return_value.read_previous.return_value = None
                report = audit.run(repo=root, private_root=root, owner_public_pem=None, owner_private_pem=b'', day=day)
            self.assertEqual(report['state'], 'HOLD_DATED_REFERENCE_UNAVAILABLE')
            fetch.assert_not_called()
