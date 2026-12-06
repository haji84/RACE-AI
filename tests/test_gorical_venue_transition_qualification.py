from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import venue_transition_qualification
from race_ai.gorical.score_privacy import VENUE_TRANSITION_METRICS_SCOPE, seal_score_metrics
from race_ai.keirin_official_run_history import storage
from research.chatgpt_dt_r1.policy import digest
from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY


REPO = Path(__file__).resolve().parents[1]
ARCHIVE = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
DAYS = ('2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01')


def score(hit, *, worse_calibration=False):
    trifecta = dict(hit1=hit, hit2=1, hit4=1, hit9=1, hit12=1, log_loss=1. if hit else 3.,
                    brier=.6 if hit else .9, confidence=.8 if hit else .3)
    if worse_calibration:
        trifecta['confidence'] = .15
    return [trifecta, dict(first=1, second=1, third=1, top3_captured=3),
            [[.8, 1], [.8, 1], [.8, 1], [.6, 0]]]


def daily_report(qual, day, registration, scored):
    count = registration['days'][day]['original_count']
    coverage = dict.fromkeys(qual._COUNT_FIELDS, 0)
    coverage.update(registered=count, scored=scored, predicted=scored, source_held=count - scored)
    return dict(schema=qual.REPLAY_SCHEMA, day=day, archive_commit=ARCHIVE,
                sample_registration_sha256=registration['registration_sha256'],
                venue_transition_rule_sha256=registration['rule_sha256'],
                baseline_model_version=qual.MODEL_VERSION, trials=1000, history_days=14,
                arms=list(qual.ARMS), counts=coverage,
                frozen_forecasts_sha256='b' * 64, official_outcomes_sha256='c' * 64,
                scope=qual.DAY_SCOPE, independent_future_races=0, production_model_changed=False,
                qualification_run_id='611', qualification_code_sha='a' * 40)


class VenueTransitionQualificationTests(TestCase):
    def test_registry_fixes_four_other_days_before_source_or_result_access(self):
        registration = venue_transition_qualification.read_registration(REPO)
        self.assertEqual(registration['archive_commit'], ARCHIVE)
        self.assertEqual(tuple(registration['days']), DAYS)
        self.assertEqual([d['original_count'] for d in registration['days'].values()], [52, 51, 30, 41])
        from race_ai.gorical import venue_transition_replay as replay

        with patch.object(replay.records, 'RecordStore') as store:
            for day, pin in (('2026-12-02', ARCHIVE), (DAYS[0], 'a' * 40)):
                with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_REGISTRATION'):
                    replay.run_venue_transition(REPO, pin, day, b'owner', qualification=True)
            store.assert_not_called()

    def test_matrix_custody_requires_same_report_cipher_and_paired_sample(self):
        qual = venue_transition_qualification
        registration = qual.read_registration(REPO)
        scores = {arm: [score(1)] for arm in qual.ARMS}
        report = daily_report(qual, DAYS[0], registration, 1)
        raw = b'owner-encrypted-test'
        public = dict(report, evidence_sha256=digest(report), metrics_cipher_sha256=sha256(raw).hexdigest())
        details = dict(report=report, private_paired_scores=scores)
        with patch.object(qual, 'open_score_metrics', return_value=details) as opened:
            result, _ = qual.check_packet(DAYS[0], registration, public, raw, b'owner')
            self.assertEqual(result, scores)
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET'):
                qual.check_packet(DAYS[0], registration, public, raw + b'changed', b'owner')
            for corrupt in (dict(report, day=DAYS[1]), dict(report, counts=dict(report['counts'], extra='secret')),
                            dict(report, counts=dict(report['counts'], result_held=1))):
                changed = dict(corrupt, evidence_sha256=digest(corrupt), metrics_cipher_sha256=sha256(raw).hexdigest())
                with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET'):
                    qual.check_packet(DAYS[0], registration, changed, raw, b'owner')
            self.assertEqual(opened.call_count, 1)
            details['private_paired_scores']['elapsed'] = []
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_QUALIFICATION_PAIRS'):
                qual.check_packet(DAYS[0], registration, public, raw, b'owner')

    def test_real_encrypted_packets_are_read_back_without_exposing_any_private_scores(self):
        qual = venue_transition_qualification
        registration = qual.read_registration(REPO)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        pub_key = key.public_key()
        spki = pub_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        score_rows = {arm: [score(int(arm != 'current'))] * 25 for arm in qual.ARMS}
        run = dict(run_id='611', attempt='1', code_sha='a' * 40)
        with TemporaryDirectory() as directory, patch.object(storage, 'PINNED_OWNER_SPKI_SHA256',
                                                            sha256(spki).hexdigest()):
            fixture = Path(directory)
            key_path = fixture / OWNER_PUBLIC_KEY
            key_path.parent.mkdir(parents=True)
            key_path.write_bytes(pub_key.public_bytes(serialization.Encoding.PEM,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo))
            packets = fixture / 'packets'
            for day in DAYS:
                folder = packets / f'gorical-venue-transition-qualification-{day}-611-1'
                folder.mkdir(parents=True)
                report = daily_report(qual, day, registration, 25)
                evidence = digest(report)
                raw = seal_score_metrics(fixture, day, report_ref=evidence, scope=VENUE_TRANSITION_METRICS_SCOPE,
                                         observed_at='2026-12-06T08:00:00Z',
                                         metrics=dict(report=report, private_paired_scores=score_rows))
                (folder / 'metrics.sealed.json').write_bytes(raw)
                public = dict(report, evidence_sha256=evidence, metrics_cipher_sha256=sha256(raw).hexdigest())
                (folder / 'summary.json').write_text(json.dumps(public), encoding='utf-8')
            result, private_metrics = qual.qualify(REPO, packets, private, **run)
            self.assertEqual((result['counts']['registered'], result['counts']['scored']), (174, 100))
            self.assertEqual(result['paired_days'], 4)
            self.assertEqual(set(result['decisions'].values()), {'FUTURE_VALIDATION_REQUIRED'})
            self.assertEqual(private_metrics['report'], result)
            self.assertNotIn('log_loss', json.dumps(result))
            self.assertEqual(result['independent_future_races'], 0)
            self.assertFalse(result['production_model_changed'])
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_QUALIFICATION_RUN'):
                qual.qualify(REPO, packets, private, **dict(run, code_sha='b' * 40))
            (folder / 'private.json').write_text('{}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_TRANSITION_QUALIFICATION_PACKET_SET'):
                qual.qualify(REPO, packets, private, **run)

    def test_hit1_gain_requires_four_days_and_keeps_calibration_guard(self):
        qual = venue_transition_qualification
        day = {arm: [score(hit, worse_calibration=(arm == 'distance_elapsed')) for _ in range(25)]
               for arm, hit in zip(qual.ARMS, (0, 1, 1), strict=True)}
        states, privacy = qual.evaluate({date: day for date in DAYS})
        self.assertEqual(states, dict(elapsed='FUTURE_VALIDATION_REQUIRED',
                                      distance_elapsed='RETROSPECTIVE_REJECTED'))
        self.assertIn('TRIFECTA_CALIBRATION_REGRESSION', privacy['decisions']['distance_elapsed']['reasons'])
        one_day = {arm: rows * 4 for arm, rows in day.items()}
        held, _ = qual.evaluate({DAYS[0]: one_day})
        self.assertEqual(set(held.values()), {'HOLD_INSUFFICIENT_PAIRED_HISTORY'})

    def test_inconclusive_or_negative_hit1_has_no_future_candidate(self):
        qual = venue_transition_qualification
        day = {arm: [score(hit) for _ in range(25)] for arm, hit in zip(qual.ARMS, (1, 1, 0), strict=True)}
        states, privacy = qual.evaluate({date: day for date in DAYS})
        self.assertEqual(states, dict(elapsed='HOLD_UNCERTAIN_HIT1', distance_elapsed='RETROSPECTIVE_REJECTED'))
        self.assertIn('MAIN_TRIFECTA_HIT1_REGRESSION', privacy['decisions']['distance_elapsed']['reasons'])
