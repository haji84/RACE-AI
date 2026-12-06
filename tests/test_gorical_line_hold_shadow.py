from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_line_hold_shadow as shadow
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY
from tests import test_gorical_freeze as fixture
from tests import test_gorical_line_hold_replay as fixture_replay
from tests.test_keirin_official_line_hold_evidence import CONTESTED


class LineHoldShadowWitnessTests(unittest.TestCase):
    def test_automatic_notice_requires_the_first_attempt_of_the_exact_bot_and_current_day(self):
        now = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
        bot = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}
        binding = dict(run_id=123, run_attempt=1, head_sha='c' * 40, day='2026-12-04')
        valid = dict(action='keirin-gorical-line-hold-source-ready',
                     repository={'id': 1416489937, 'full_name': 'haji84/RACE-AI'},
                     sender=bot, client_payload=binding)
        with TemporaryDirectory() as folder:
            payload = Path(folder) / 'event.json'
            env = dict(GITHUB_EVENT_NAME='repository_dispatch', GITHUB_ACTOR=bot['login'],
                       GITHUB_ACTOR_ID=str(bot['id']), GITHUB_EVENT_PATH=str(payload))
            payload.write_text(json.dumps(valid))
            self.assertEqual(shadow.source_notice(env, now), binding)
            invalid = (
                dict(valid, repository={'id': 99, 'full_name': 'haji84/RACE-AI'}),
                dict(valid, sender=dict(bot, type='User')),
                dict(valid, action='keirin-official-sp-source-ready'),
                dict(valid, client_payload=dict(binding, run_attempt=2)),
                dict(valid, client_payload=dict(binding, run_attempt=True)),
                dict(valid, client_payload=dict(binding, head_sha='main')),
                dict(valid, client_payload=dict(binding, day='2026-12-03')),
                dict(valid, client_payload=dict(binding, unexpected=True)),
            )
            for case in invalid:
                with self.subTest(case=case):
                    payload.write_text(json.dumps(case))
                    with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_SOURCE_NOTICE'):
                        shadow.source_notice(env, now)
            payload.write_text(json.dumps(valid))
            with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_SOURCE_NOTICE'):
                shadow.source_notice(dict(env, GITHUB_ACTOR_ID='999'), now)
            self.assertIsNone(shadow.source_notice(dict(GITHUB_EVENT_NAME='workflow_dispatch'), now))

    def test_producer_artifact_binds_cipher_scope_and_native_job_clock(self):
        fixture.GoricalFreezeTests.setUpClass()
        pin = patch.object(shadow.codec.storage, 'PINNED_OWNER_SPKI_SHA256', fixture.GoricalFreezeTests.pin)
        pin.start()
        self.addCleanup(pin.stop)
        day = '2026-12-04'
        head = 'c' * 40
        sealed_at = datetime(2026, 12, 4, 5, tzinfo=timezone.utc)
        prepared = dict(schema=shadow.replay.PREPARED_SCHEMA, scope=shadow.replay.PROSPECTIVE_SCOPE,
                        day_jst=day, code_commit=head, producer_run_id='123', source_run_id='456',
                        index_commit='e' * 40, prepared_races=1, target_result_reads=0, provider_source_requests=0,
                        slots=[dict(slot_sha256='a' * 64, cutoff_at=(sealed_at + timedelta(hours=2)).isoformat())])
        with TemporaryDirectory() as root:
            key = Path(root) / OWNER_PUBLIC_KEY
            key.parent.mkdir(parents=True)
            key.write_bytes(fixture.GoricalFreezeTests.public)
            raw = shadow.seal_score_metrics(root, day, report_ref=digest(prepared), scope=shadow.CIPHER_SCOPE,
                                            observed_at=sealed_at.isoformat(), metrics=dict(report=prepared))
        report = dict(prepared, evidence_sha256=digest(prepared), metrics_cipher_sha256=sha256(raw).hexdigest())
        bundle = dict(commit=head, run_id=123, report=report, members={shadow.CIPHER: raw},
                      started_at=sealed_at - timedelta(minutes=1), completed_at=sealed_at + timedelta(minutes=1),
                      artifact_created_at=sealed_at)
        self.assertEqual(shadow._checked_producer(bundle, head, '123'), (day, prepared, raw, sealed_at))
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_SEALED_CLOCK'):
            shadow._checked_producer(dict(bundle, completed_at=sealed_at - timedelta(seconds=1)), head, '123')
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_SEALED_CLOCK'):
            shadow._checked_producer(dict(bundle, artifact_created_at=sealed_at - timedelta(seconds=1)), head, '123')
        with self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_SHADOW_PRODUCER_CIPHER_BINDING'):
            shadow._checked_producer(dict(bundle, members={shadow.CIPHER: raw + b'\n'}), head, '123')

    def test_independent_reader_rebuilds_contest_card_inputs_without_replaying_the_forecast(self):
        card, proof = fixture_replay.LineHoldReplayTests().source(CONTESTED)
        cutoff = shadow.clock(card['official_cutoff_at'])
        day = cutoff.astimezone(shadow.replay.RACE_TIMEZONE).date().isoformat()
        before = cutoff - timedelta(minutes=25)
        card['contest_layout'] = [[1, (2, 7), 3], [4, 5], [6]]
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=(), history_verifier=Mock())
        case = shadow.replay._forecast_case(
            card['race_id'], card, proof, reader, shadow.VenueStore.load(), shadow.replay.SimulationConfig(),
            before, fixture_replay.SOURCE_RUN, cohort='prospective', compare_contest=True)
        slots = shadow._rows([case], day)
        prepared = dict(slots=slots, source_run_id=fixture_replay.SOURCE_RUN, index_commit='a' * 40)
        first = {'started_at': before - timedelta(minutes=1)}
        current = Mock(index={'originals': {}})
        args = SimpleNamespace(repo=Path('.'))
        malformed = dict(case['contest_forecast'], marginals=[])
        updates = dict(contest_forecast=malformed, contest_forecast_sha256=digest(malformed))
        configurations = ((card['contest_layout'], case, None, True),
                          ([[1, (2, 6), 3], [4, 5], [7]], case, None, False),
                          (card['contest_layout'], dict(case, **updates), None, False),
                          (card['contest_layout'], case, OSError('fixture geometry'), False))
        venues = shadow.VenueStore.load()
        for layout, sealed_case, venue_failure, candidate_verified in configurations:
            with (self.subTest(layout=layout, candidate_verified=candidate_verified),
                  patch.object(shadow.contest_study, 'study_active', return_value=True),
                  patch.object(shadow.VenueStore, 'load', return_value=venues, side_effect=venue_failure),
                  patch.object(shadow, 'datetime') as simulated_clock,
                  patch.object(shadow, '_checked_producer', return_value=(day, prepared, b'cipher', before)),
                  patch.object(shadow, 'open_score_metrics', return_value=dict(report=prepared, cases=[sealed_case])),
                  patch.object(shadow, '_current_store', return_value=current),
                  patch.object(shadow.replay, '_restore_cards', return_value=(
                      {card['race_id']: (dict(card, contest_layout=layout), proof)}, 0, 0)) as restore,
                  patch.object(shadow.replay, 'predict') as simulate):
                simulated_clock.now.return_value = before + timedelta(minutes=1)
                witnessed = shadow._readback(args, first, 'd' * 40, '123', b'fixture', None)
            self.assertTrue(restore.call_args.kwargs['include_contest_layout'])
            self.assertEqual(witnessed['slots'], slots)
            self.assertEqual(witnessed.get('contest_study_sha256'),
                             shadow.contest_study.STUDY_SHA256 if candidate_verified else None)
            simulate.assert_not_called()

    def test_only_the_separately_read_back_slots_with_real_t15_margin_qualify(self):
        cutoff = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
        late = dict(slot_sha256='c' * 64, cutoff_at=(cutoff - timedelta(minutes=1)).isoformat())
        timely = dict(slot_sha256='d' * 64, cutoff_at=cutoff.isoformat())
        unread = dict(slot_sha256='e' * 64, cutoff_at=cutoff.isoformat())
        closed = cutoff - timedelta(minutes=15)
        prepared = dict(slots=[late, timely, unread], evidence_sha256='a' * 64, metrics_cipher_sha256='b' * 64)
        checked = dict(slots=[late, timely], producer_evidence_sha256='a' * 64, metrics_cipher_sha256='b' * 64)
        same = dict(run_id=123, commit='f' * 40)
        first = dict(same, job_id=1, artifact_id=11, runner_id=10, report=prepared,
                     completed_at=closed - timedelta(minutes=2))
        second = dict(same, job_id=2, artifact_id=22, runner_id=20, report=checked,
                      started_at=closed - timedelta(minutes=1), completed_at=closed)
        self.assertEqual(shadow._verified_slots(first, second), [timely])
        for change in (
            dict(runner_id=10), dict(job_id=1), dict(run_id=456),
            dict(report=dict(checked, producer_evidence_sha256='8' * 64)),
            dict(report=dict(checked, slots=[dict(timely, cutoff_at=(cutoff + timedelta(hours=1)).isoformat())])),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                shadow._verified_slots(first, dict(second, **change))
        equally_but_later = dict(second, completed_at=closed + timedelta(seconds=1))
        self.assertEqual(shadow._verified_slots(first, equally_but_later), [])
