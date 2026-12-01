"""Source-free verification of the single protected prior-pair replay receipt."""
from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import keirin_dt_r1_prior_pair_evidence as prior


def receipt():
    return dict(run_id=46602568620, commit=prior.PRIOR_CODE_COMMIT, job_id=123,
                artifact_id=15465840143, archive_sha256=prior.PRIOR_RECEIPT_SHA256,
                packet={'run': {'status': 'completed', 'conclusion': 'success', 'run_attempt': 1}},
                report=dict(schema='DT_R1_CODEX_PRIMARY_SETTLEMENT_V1',
                            scope='REGISTERED_DAY_FIRST_T15_EXACT_PRIMARY_PAIR',
                            day_jst=prior.DAY, state='DT_CODEX_PRIMARY_PAIR_SCORED',
                            reader_run_id=prior.PRIOR_RUN_ID, reader_code_commit=prior.PRIOR_CODE_COMMIT,
                            forecast_archive_commit=prior.PRIOR_ARCHIVE,
                            result_archive_commit=prior.PRIOR_ARCHIVE, independently_timed_candidates=40,
                            owner_originals_replayed=40, forecast_holds={'SAVED_ORIGINAL_MISSING': 19},
                            exact_primary_comparison={'primary': {'independently_timed': 40, 'replayed': 40}},
                            metrics={'paired_codex': dict(codex_independently_timed=40, codex_replayed=40,
                                     dt_r1_replayed=40, same_source_originals=40, replay_holds={})}))


class PriorReceiptTests(unittest.TestCase):
    def test_returns_only_safe_bound_evidence(self):
        client = object()
        with patch.object(prior.reader, 'fetch_report', return_value=receipt()) as fetch:
            proof = prior.authenticate_prior_pair(client, prior.DAY)
        fetch.assert_called_once_with(client, '46602568620')
        self.assertEqual(proof, dict(prior_pair_run_id='46602568620', prior_pair_job_id=123,
            prior_pair_artifact_id=15465840143, prior_pair_receipt_archive_sha256=prior.PRIOR_RECEIPT_SHA256,
            prior_pair_reader_code_commit=prior.PRIOR_CODE_COMMIT,
            prior_forecast_archive_commit=prior.PRIOR_ARCHIVE, independently_replayed_pairs=40))

    def test_rejects_replacement_retry_and_partial_receipts(self):
        for change in (
            lambda r: r.update(archive_sha256='0' * 64),
            lambda r: r.update(artifact_id=15465840144),
            lambda r: r['packet']['run'].update(run_attempt=2),
            lambda r: r['packet']['run'].update(conclusion='failure'),
            lambda r: r['report'].update(result_archive_commit='0' * 40),
            lambda r: r['report'].update(owner_originals_replayed=39),
            lambda r: r['report']['exact_primary_comparison']['primary'].update(replayed=39),
            lambda r: r['report']['metrics']['paired_codex'].update(replay_holds={'REPLAY_FAILED': 1}),
        ):
            raw = receipt()
            change(raw)
            with self.subTest(raw=raw), patch.object(prior.reader, 'fetch_report', return_value=raw):
                with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_RECEIPT_UNVERIFIED$'):
                    prior.authenticate_prior_pair(object(), prior.DAY)

    def test_does_not_fetch_receipt_for_other_day(self):
        with patch.object(prior.reader, 'fetch_report') as fetch:
            with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_RECEIPT_UNVERIFIED$'):
                prior.authenticate_prior_pair(object(), '2026-12-02')
        fetch.assert_not_called()


class PriorArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Archive Fixture')
        self.commit()
        self.root = self.git('rev-parse', 'HEAD')
        self.paths = prior._forecast_trees()
        for path in self.paths:
            file = self.work / path / 'synthetic'
            file.parent.mkdir(parents=True)
            file.write_text('synthetic cipher placeholder\n')
        self.commit()
        previous = self.git('rev-parse', 'HEAD')
        self.index = dict(registry={'cipher_sha256': 'registry'}, originals={
            f'fixture-{n}': {'cipher_sha256': f'original-{n}'} for n in range(41)
        }, results={f'fixture-{n}': [{'cipher_sha256': f'result-{n}'}] for n in range(14)})
        self.source = SimpleNamespace(head=previous, day=prior.DAY, index=self.index)
        pin = patch.object(prior, 'PRIOR_ARCHIVE', previous)
        pin.start()
        self.addCleanup(pin.stop)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.work), *args], text=True).strip()

    def commit(self, message='synthetic archive'):
        self.git('add', '-A')
        self.git('commit', '-qm', message, '--allow-empty')

    def verify(self, index):
        return prior.verify_unchanged_originals(self.work, self.source, SimpleNamespace(
            head=self.git('rev-parse', 'HEAD'), day=prior.DAY, index=index))

    def test_accepts_added_result_and_preserves_old_revision(self):
        self.commit()
        index = deepcopy(self.index)
        index['results']['fixture-0'].append({'cipher_sha256': 'new-revision'})
        index['results']['fixture-14'] = [{'cipher_sha256': 'new-result'}]
        self.verify(index)

    def test_rejects_missing_or_changed_trees(self):
        path = self.work / self.paths[0] / 'synthetic'
        path.write_text('substituted bytes\n')
        self.commit()
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_FORECAST_TREES_UNVERIFIED$'):
            self.verify(self.index)
        path.unlink()
        self.commit()
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_FORECAST_TREES_UNVERIFIED$'):
            self.verify(self.index)

    def test_rejects_same_tree_on_side_branch(self):
        self.git('checkout', '-q', '-b', 'side', self.root)
        self.git('checkout', self.source.head, '--', '.')
        self.commit('independent side branch')
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_ARCHIVE_LINEAGE_UNVERIFIED$'):
            self.verify(self.index)

    def test_rejects_deleted_or_reordered_result_history(self):
        self.commit()
        index = deepcopy(self.index)
        index['results']['fixture-0'].insert(0, {'cipher_sha256': 'unexpected-revision'})
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_RESULT_HISTORY_UNVERIFIED$'):
            self.verify(index)
        del index['results']['fixture-0']
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_RESULT_HISTORY_UNVERIFIED$'):
            self.verify(index)

    def test_rejects_replaced_official_original(self):
        self.commit()
        index = deepcopy(self.index)
        index['originals']['fixture-0']['cipher_sha256'] = 'unrelated'
        with self.assertRaisesRegex(ValueError, '^DT_R1_PRIOR_PAIR_OFFICIAL_ORIGINALS_UNVERIFIED$'):
            self.verify(index)
