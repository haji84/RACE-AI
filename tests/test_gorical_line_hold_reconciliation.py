from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_run_history as codec
from race_ai.gorical import score_privacy
from scripts import keirin_gorical_line_hold_reconcile as recovery
from scripts.keirin_gorical import _seal_metrics_report
from scripts.keirin_gorical_line_hold_result_plan import RetainedResultRevision
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests import test_gorical_freeze as freeze_fixture
from tests.test_keirin_nationwide_cipher_history import git


DAY, ORIGIN = '2026-12-04', '101'
NOW = datetime(2026, 12, 5, 0, 31, tzinfo=timezone.utc)
VALID, WITHDRAWN = 'a' * 64, 'b' * 64


class LineHoldReconciliationTests(TestCase):
    @classmethod
    def setUpClass(cls):
        freeze_fixture.GoricalFreezeTests.setUpClass()
        cls.owner = freeze_fixture.GoricalFreezeTests

    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        base = Path(root.name)
        remote = base / 'archive.git'
        git(base, 'init', '--bare', '-b', archive.BRANCH, str(remote))
        self.repo = base / 'reader'
        git(base, 'clone', str(remote), str(self.repo))
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'Fixture archive')
        self.first = git(self.repo, 'rev-parse', 'HEAD')
        for ref in (f'refs/heads/{archive.BRANCH}', recovery.RESULT_REF):
            git(self.repo, 'push', 'origin', f'{self.first}:{ref}')
        key_path = self.repo / OWNER_PUBLIC_KEY
        key_path.parent.mkdir(parents=True)
        key_path.write_bytes(self.owner.public)
        pin = patch.object(codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.owner.pin)
        pin.start()
        self.addCleanup(pin.stop)

    def _new_public_revision(self):
        parent = recovery._fetch_results(self.repo)
        changed = self.repo / 'results' / f'{DAY}.json'
        changed.parent.mkdir(exist_ok=True)
        changed.write_text(parent, encoding='utf-8')
        git(self.repo, 'add', str(changed))
        tree = git(self.repo, 'write-tree')
        tip = git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                  'commit-tree', tree, '-p', parent, '-m', 'New timestamp or result')
        git(self.repo, 'push', 'origin', f'{tip}:{recovery.RESULT_REF}')
        return tip

    def test_unchanged_canonical_results_do_not_recompute_and_withdrawals_are_retained(self):
        key = Mock(return_value=self.owner.private)
        result = Mock(return_value={ORIGIN: RetainedResultRevision(WITHDRAWN, False, False)})

        def score(args, private):
            self.assertEqual(private, self.owner.private)
            report = dict(day_jst=args.day, origin_run_id=args.origin_run_id, archive_commit=args.archive_commit,
                          result_commit=args.result_commit, scored_races=int(valid))
            return _seal_metrics_report(args, report, {'sensitive': 'fixture'},
                                        score_privacy.OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)

        valid = False
        with (patch.object(recovery, 'reconciliation_candidates', result),
              patch.object(recovery.keeper, 'retained_slots',
                           side_effect=lambda _repo, _pin, day: {VALID} if day == DAY else set()),
              patch.object(recovery, '_score', side_effect=score) as mocked_score):
            with self.subTest('pending result never opens the key'):
                initial = recovery.reconcile(self.repo, now=NOW, read_private=key, synthetic_local=True)
                self.assertEqual(initial['outcomes_written'], 0)
                key.assert_not_called()
            valid = True
            result.return_value = {ORIGIN: RetainedResultRevision(VALID, True, True)}
            settled_pin = self._new_public_revision()
            settled = recovery.reconcile(self.repo, now=NOW, read_private=key, synthetic_local=True)
            self.assertEqual(settled['outcomes_written'], 1)
            key.assert_called_once()
            self._new_public_revision()
            retry = recovery.reconcile(self.repo, now=NOW, read_private=key, synthetic_local=True)
            self.assertEqual(retry['outcomes_written'], 0)
            self.assertEqual(retry['archive_commit'], settled['archive_commit'])
            mocked_score.assert_called_once()
            key.assert_called_once()
            valid = False
            result.return_value = {ORIGIN: RetainedResultRevision(WITHDRAWN, False, True)}
            withdrawal_pin = self._new_public_revision()
            withdrawn = recovery.reconcile(self.repo, now=NOW, read_private=key, synthetic_local=True)
            self.assertEqual(withdrawn['outcomes_written'], 1)
        tip = withdrawn['archive_commit']
        self.assertNotEqual(tip, settled['archive_commit'])
        newer = recovery._index_at(self.repo, tip, DAY)['origins'][ORIGIN]
        self.assertEqual(newer['result_commit'], withdrawal_pin)
        self.assertEqual(newer['state_sha256'], WITHDRAWN)
        old_summary, old_cipher = recovery._paths(DAY, ORIGIN, settled_pin)
        self.assertIn(b'"scored_races":1', archive.read_blob_bytes(self.repo, tip, old_summary))
        self.assertNotIn(b'sensitive', archive.read_blob_bytes(self.repo, tip, old_cipher))

    def test_first_reconciliation_recovers_a_match_withdrawn_since_the_original_notification(self):
        matched = self._new_public_revision()
        unverified = self._new_public_revision()
        withdrawn = self._new_public_revision()
        states = {
            matched: RetainedResultRevision(VALID, True, True),
            unverified: RetainedResultRevision('c' * 64, True, True),
            withdrawn: RetainedResultRevision(WITHDRAWN, False, True),
        }

        def score(args, _private):
            report = dict(day_jst=args.day, origin_run_id=args.origin_run_id, archive_commit=args.archive_commit,
                          result_commit=args.result_commit, scored_races=int(args.result_commit == matched))
            return _seal_metrics_report(args, report, {}, score_privacy.OFFICIAL_LINE_HOLD_OUTCOMES_METRICS_SCOPE)

        with (patch.object(recovery, 'reconciliation_candidates',
                           side_effect=lambda _repo, _archive, result, _day, **_: {ORIGIN: states[result]}),
              patch.object(recovery.keeper, 'retained_slots',
                           side_effect=lambda _repo, _pin, day: {VALID} if day == DAY else set()),
              patch.object(recovery, '_score', side_effect=score)):
            recovered = recovery.reconcile(self.repo, now=NOW, read_private=lambda: self.owner.private, synthetic_local=True)
        self.assertEqual(recovered['outcomes_written'], 2)
        pin = recovered['archive_commit']
        self.assertEqual(recovery._index_at(self.repo, pin, DAY)['origins'][ORIGIN]['result_commit'], withdrawn)
        for result, scored in ((matched, b'1'), (withdrawn, b'0')):
            path, _ = recovery._paths(DAY, ORIGIN, result)
            self.assertIn(b'"scored_races":' + scored, archive.read_blob_bytes(self.repo, pin, path))
        false_match, _ = recovery._paths(DAY, ORIGIN, unverified)
        self.assertIsNone(archive.read_blob_bytes(self.repo, pin, false_match))

    def test_entrypoint_holds_without_the_protected_runtime(self):
        with (patch.dict('os.environ', {}, clear=True),
              patch('sys.argv', ['prog', '--repo', str(self.repo)]),
              patch.object(recovery, 'reconcile') as reconcile, redirect_stdout(StringIO())):
            self.assertNotEqual(recovery.main(), 0)
        reconcile.assert_not_called()
