"""Synthetic owner-codec tests; no real key, source access or live forecast claim."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import importlib
from io import StringIO
from collections import Counter
import json
from math import nextafter
import os
from pathlib import Path
from platform import python_version
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_nationwide_auto_storage as storage
from race_ai.keirin_github_origin_evidence import MAX_ARCHIVE_BYTES
from race_ai.keirin_github_evidence_client import GitHubEvidenceError
from race_ai import keirin_official_run_history as codec
from research.chatgpt_dt_r1.policy import digest
from tests.test_keirin_learned_official_inputs import _original
from tests import test_keirin_official_nationwide_extension as official_fixture
from tests.test_keirin_official_sp_receipt import detail_data, html
from tests.test_keirin_official_form_history import profile


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime.fromisoformat('2030-01-15T02:01:00+00:00')


def nine_rider_original():
    """Nine invented source-bound riders, for the largest supported field."""
    from race_ai import keirin_official_nationwide_extension as ext
    from race_ai import keirin_nationwide_auto_generator as old_model
    args = official_fixture.NationwideExtensionTests().baseline_arguments()
    when = args.pop('now')
    card = args['card_arguments']
    card['list_raw'] = card['list_raw'].replace('Ｌ級ガールズ選抜'.encode(), 'Ｓ級選抜'.encode())
    card['list_sha256'] = sha256(card['list_raw']).hexdigest()
    data = detail_data(9)
    for rider in data['SJ0315']['sensyuTypeInfo']:
        rider.update(kyuhan='S1', heikinTokuten='51.25')
    data['SC0201']['C0201data']['encSelParaR'] = 'C' * 64
    positions = (1, 2, 3, 5, 6, 8, 9, 11, 12)
    data['SJ0314'] = dict(resultCd=0, narabiyoso=dict(lineKeitai='四分戦', lineKeitaiClass='yonbusen',
        errFlg='false', ryoikiFlg='true', kyoHyoji='false', maxAxixY=1, teikyo='架空紙',
        shaban=[dict(shaban=str(car), ichi=str(pos)) for car, pos in enumerate(positions, 1)]))
    scripts = args['prediction_scripts']
    extra = '<button onclick="btnClickOfFrame(\'SJ0321\')">予想情報</button>'
    extra += ''.join('<script src="' + path + '"></script>' for path in (*scripts, ext.LINE_VIEW_PATH))
    raw = html(data).replace(b'var jsonData', b'var displayingSyoriKbn = 1; var jsonData')
    card['detail_raw'] = raw.replace(b'</body>', extra.encode() + b'</body>')
    card['detail_sha256'] = sha256(card['detail_raw']).hexdigest()
    view = '\n'.join(ext._LINE_VIEW_FRAGMENTS).encode()
    card['line_view_source'] = dict(raw_bytes=view, expected_sha256=sha256(view).hexdigest(), observed_at=when)
    marks = json.loads(args['prediction_source']['raw_bytes'])
    for car in (8, 9):
        marks['sensyuTypeInfo'].append(dict(syaban=str(car), sensyuRegistNo=f'99{car:04d}',
            sensyuName=f'架空選手{car}', sensyuComment='架空コメント'))
    raw = json.dumps(marks, ensure_ascii=False).encode()
    args['prediction_source'].update(raw_bytes=raw, expected_sha256=sha256(raw).hexdigest())
    args['profile_sources'] = []
    for car in range(1, 10):
        registration = f'99{car:04d}'
        raw = profile(registration).replace('試験選手'.encode(), f'架空選手{car}'.encode())
        raw = raw.replace(b'2026/11/20', b'2030/01/15').replace(b'51.00', b'51.25')
        raw = raw.replace('Ｌ級１班'.encode(), b'S1')
        args['profile_sources'].append(dict(registration_id=registration, raw_bytes=raw,
            expected_sha256=sha256(raw).hexdigest(), observed_at=when, http_status=200,
            source_url='https://keirin.jp/sp/racerracentrecord?snum=' + registration))
    snapshot = ext.build_baseline_candidate(**args, now=when)['snapshot']
    baseline = old_model.generate_A_B(snapshot, generated_at=when.isoformat())
    payload, original = _original()
    for record in (payload, original):
        record.update(snapshot=snapshot, baseline=baseline)
    payload['baseline_arguments'] = args
    return payload, original


def second_race_original():
    """Rebuild the fixture from a distinct synthetic official race card."""
    from race_ai import keirin_official_nationwide_extension as ext
    from race_ai import keirin_nationwide_auto_generator as old_model

    payload, original = _original()
    args = payload['baseline_arguments']
    card = args['card_arguments']
    when = old_model.when(original['baseline']['generated_at'])
    card['race_number'] = 2
    card['list_raw'] = card['list_raw'].replace('架空区分'.encode(), 'Ｌ級ガールズ選抜'.encode())
    card['detail_raw'] = card['detail_raw'].replace(b'"selRaceNo": 1', b'"selRaceNo": 2')
    for page in ('list', 'detail'):
        card[page + '_sha256'] = sha256(card[page + '_raw']).hexdigest()
    snapshot = ext.build_baseline_candidate(**args, now=when)['snapshot']
    rid = snapshot['race_id']
    baseline = old_model.generate_A_B(snapshot, generated_at=when.isoformat())
    for record in (payload, original):
        record.update(race_id=rid, snapshot=snapshot, baseline=baseline)
    proof = original['origin_receipts']['baseline_origin']
    proof['race_id'] = rid
    proof['evidence_sha256'] = old_model.digest({k: v for k, v in proof.items() if k != 'evidence_sha256'})
    return payload, original


class FixedProfileFixtureTests(unittest.TestCase):
    def setUp(self):
        from research.chatgpt_dt_r1.test_official_inputs import OfficialInputTests
        from scripts import keirin_dt_r1_future_shadow as shadow

        fixture = OfficialInputTests()
        fixture.setUp()
        history = fixture.history(fixture.project())
        prior = SimpleNamespace(arguments=lambda *_: dict(history_records=[history],
                                                            history_verifier=fixture.verifier))
        self.shadow = shadow
        self.payload, self.original = fixture.payload, fixture.original
        self.at = fixture.at
        self.store = SimpleNamespace(head='b' * 40,
            index=dict(originals={self.original['race_id']: {'synthetic': True}}))
        self.model, venues = shadow.load_frozen(ROOT)
        inputs = dict(store=self.store, payload=self.payload, original=self.original, trained=self.model,
                      venues=venues, private=None, client=None, cache={}, clock=lambda: NOW)
        with patch.object(shadow.records, 'admit_original', return_value=(self.original, {})):
            self.warm, _, self.proof = shadow._candidate(**inputs, official_history=prior)
            self.cold, _, _ = shadow._candidate(**inputs)
        self.assertEqual(self.warm['input_sha256'], self.cold['input_sha256'])
        self.assertEqual(self.warm['history_evidence']['official_support']['history_races'], 1)
        self.assertEqual(self.cold['history_evidence']['official_support']['history_races'], 0)
        self.assertNotEqual(self.warm['feature_input_sha256'], self.cold['feature_input_sha256'])

    def _control_material(self, forecast):
        return self.shadow._shared_material(self.warm, self.payload, self.original, self.store, self.proof,
                                            control=forecast)['no_history_control']

    def test_one_ulp_change_rejects_exact_cold_replay_even_with_unchanged_rankings(self):
        from research.chatgpt_dt_r1.pipeline import forecast_row
        from scripts import keirin_dt_r1_future_settle as settlement

        forecast = forecast_row(self.model, self.cold, prediction_at=self.at)
        sealed = self._control_material(forecast)
        ticket = forecast['trifectas'][0]
        ticket['probability'] = nextafter(ticket['probability'], 0.0)
        rebuilt = self._control_material(forecast)
        self.assertFalse(settlement._same(sealed, rebuilt))
        self.assertEqual(settlement.classify_control_difference(sealed, rebuilt),
                         'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED')

    def test_fixed_profile_repeats_warm_forecast_and_cold_markets(self):
        import numpy as np
        from research.chatgpt_dt_r1 import replay_numerics

        profiles = replay_numerics._profiles()
        if 'openblas_haswell' not in profiles:
            self.skipTest('Haswell/AVX2 profile unavailable on this CPU')
        environment = dict(profiles['openblas_haswell'], **profiles.get('numpy_without_avx512', {}))
        environment.update(OMP_NUM_THREADS='4', OPENBLAS_NUM_THREADS='4',
                           OPENBLAS_DEFAULT_NUM_THREADS='4', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
        runtime = replay_numerics.HASWELL_AVX2_RUNTIME
        model = self.model.to_dict()
        sealed_at = (NOW + timedelta(seconds=1)).isoformat()

        def run(role, row):
            request = dict(model=model, role=role, prediction_started_at=self.at, prediction_at=sealed_at,
                           row=replay_numerics.wire(dict(row, features=row['features'].tolist())))
            command = [sys.executable, '-m', 'research.chatgpt_dt_r1.replay_numerics', '--recover-with-runtime']
            child = subprocess.run(command, cwd=ROOT, env=environment, input=json.dumps(request, allow_nan=False),
                                   text=True, capture_output=True, check=True, timeout=15)
            receipt = json.loads(child.stdout)
            if receipt['runtime'] != runtime:
                self.skipTest(f"Fixed runtime unconfirmed: {receipt['runtime']}")
            forecast = receipt['forecast']
            self.assertEqual(forecast['status'], 'READY')
            self.assertEqual(forecast['model_sha256'], model['model_sha256'])
            self.assertEqual(forecast['feature_input_sha256'], row['feature_input_sha256'])
            return forecast

        def fingerprints():
            warm = run('forecast', self.warm)
            cold = run('no_history_control', self.cold)
            return dict(warm_forecast_sha256=digest(warm),
                        cold_markets_sha256=self._control_material(cold)['markets_sha256'])

        hashes = fingerprints()
        self.assertEqual(hashes, fingerprints())
        evidence = dict(model_sha256=model['model_sha256'], runtime=runtime, python=python_version(),
                        numpy=np.__version__, warm_input_sha256=self.warm['feature_input_sha256'],
                        cold_input_sha256=self.cold['feature_input_sha256'], **hashes)
        print('DT_R1_SYNTHETIC_FIXED_PROFILE ' + json.dumps(evidence, sort_keys=True))


class FutureShadowTests(unittest.TestCase):
    def test_order_only_scope_uses_the_existing_model_id_and_separate_model_pin(self):
        baseline = self.api.shadow_identity()
        candidate = self.api.shadow_identity(order_only=True)
        self.assertEqual(candidate['model_id'], baseline['model_id'])
        self.assertNotEqual(candidate['model_sha256'], baseline['model_sha256'])
        self.assertEqual(candidate['feature_count'], 106)
        self.assertEqual(baseline['feature_count'], 462)
        with self.assertRaisesRegex(ValueError, 'AMBIGUOUS_SHADOW_MODEL'):
            self.api.shadow_identity(codex=True, order_only=True)

    def test_order_only_cli_success_is_recognized_by_the_protected_step(self):
        report = {'state': self.api._report_state(True, False, True)}
        argv = ['--repo', '.', '--private-root', str(self.root), '--output', str(self.output),
                '--owner-public-pem', 'owner.pem', '--dt-producer-run', '123', '--order-only']
        with (patch.object(self.api, 'run_future_shadow', return_value=report) as run,
              redirect_stdout(StringIO()) as stream):
            self.assertEqual(self.api.main(argv), 0)
        self.assertEqual(json.loads(stream.getvalue()), report)
        self.assertTrue(run.call_args.kwargs['order_only'])

    def test_order_only_original_uses_the_frozen_input_clock_and_new_seal_clock(self):
        frozen_report = self.produce()
        baseline = next(entry for entry in self.manifest()['entries'] if entry['cipher'])
        base_path = self.output / baseline['cipher']['file']
        baseline_payload = codec.decrypt_evidence(base_path.read_bytes(), self.private)
        base_history = baseline_payload['feature_row']['history_evidence']['official_support']
        base_clock = baseline['clocks']['input_at']
        history = SimpleNamespace(arguments=lambda payload, original, at: self.assertEqual(at, base_clock) or {})
        self.current += timedelta(seconds=1)
        self.output = self.root / 'order-only'
        report = self.produce(order_only=True, official_history=history,
            codex_peer=dict(dt_producer_run_id='123', dt_manifest_sha256=frozen_report['manifest_sha256']),
            codex_inputs={baseline['slot_sha256']: (baseline['bindings']['input_sha256'],
                baseline['clocks']['cutoff_at'], base_clock, digest(base_history))})
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        self.assertEqual(report['result_reads'], 0)
        fresh = next(entry for entry in self.manifest()['entries'] if entry['cipher'])
        saved = codec.decrypt_evidence((self.output / fresh['cipher']['file']).read_bytes(), self.private)
        self.assertEqual(saved['schema'], self.api.ORDER_ONLY_PRIVATE_SCHEMA)
        self.assertEqual(saved['shared_material']['baseline_input_at'], base_clock)
        self.assertEqual(saved['shared_material']['history'], base_history)
        self.assertNotEqual(saved['forecast']['model_sha256'], baseline_payload['forecast']['model_sha256'])
        self.assertEqual(saved['forecast']['model_id'], baseline_payload['forecast']['model_id'])
        self.assertEqual(fresh['bindings']['input_sha256'], baseline['bindings']['input_sha256'])
        self.assertGreater(fresh['clocks']['seal_started_at'], baseline['clocks']['seal_started_at'])
        self.assertEqual(codec.decrypt_evidence(base_path.read_bytes(), self.private), baseline_payload)
        with self.assertRaisesRegex(ValueError, 'MANIFEST_SCHEMA'):
            self.api.verify_output(self.output)

    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin = sha256(key.public_key().public_bytes(serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        self.api = importlib.import_module('scripts.keirin_dt_r1_future_shadow')
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / 'safe'
        self.payload, self.original = _original()
        self.rid = self.original['race_id']
        self.day = self.original['day_jst']
        self.ids = [f'2030011598{i:02d}' for i in range(1, 79)]
        self.registry = dict(event_day=self.day, registered_race_ids=self.ids,
                             day_inventory_complete=True)
        self.registry_meta = dict(kind='registry', evidence_sha256='1' * 64,
            cipher_sha256='2' * 64, observed_at=NOW.isoformat(),
            producer_commit='3' * 40, producer_run_id='123')
        self.original_meta = dict(kind='original', race_id=self.rid,
            evidence_sha256='4' * 64, cipher_sha256='5' * 64,
            baseline_cipher_sha256='a' * 64, cutoff_at=self.original['snapshot']['published_cutoff_at'],
            observed_at=NOW.isoformat(), producer_commit='3' * 40, producer_run_id='123')
        self.reads = []
        def read(meta, private):
            self.reads.append(meta['kind'])
            self.assertEqual(private, self.private)
            if meta['kind'] == 'registry':
                return {'registry': self.registry, 'observed_at': NOW.isoformat()}
            if meta['kind'] == 'original':
                return deepcopy(self.payload)
            raise AssertionError('Prediction mode must never read results')
        self.store = SimpleNamespace(day=self.day, head='b' * 40,
            index=dict(registry=self.registry_meta, originals={self.rid: self.original_meta},
                       results={self.rid: [{'kind': 'result'}]}), read=read)
        self.env = dict(GITHUB_ACTIONS='true', GITHUB_REPOSITORY='haji84/RACE-AI',
            GITHUB_REPOSITORY_ID='1416489937', GITHUB_REF='refs/heads/main',
            GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ID='456', GITHUB_SHA='c' * 40,
            GITHUB_WORKFLOW_REF='haji84/RACE-AI/.github/workflows/keirin-result-live.yml@refs/heads/main',
            GITHUB_JOB='observe-results', RACE_AI_KEIRIN_AB_GIT_STORE_ENABLED='true')
        self.current = NOW
        self.stack = []
        for patched in (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', self.pin),
            patch.object(self.api.records, 'replay_registry', return_value=self.registry),
            patch.object(self.api.records, 'admit_original',
                side_effect=lambda *a, **k: (deepcopy(self.original), {'synthetic': True})),
        ):
            self.stack.append(patched.start()); self.addCleanup(patched.stop)
        self.admit = self.stack[-1]

    def produce(self, **kwargs):
        return self.api.produce_day(store=self.store, repo=ROOT, output=self.output,
            owner_public_pem=self.public, owner_private_pem=self.private,
            code_commit='c' * 40, origin_client=object(), clock=lambda: self.current, **kwargs)

    def manifest(self):
        return json.loads((self.output / 'manifest.json').read_bytes())

    def test_official_history_changes_the_input_and_replays_from_the_sealed_policy(self):
        self._assert_official_history_replays(paired=True)

    def test_preexisting_v2_official_history_replays_without_a_paired_control(self):
        with patch.object(self.api, '_no_history_forecast', return_value=None):
            self._assert_official_history_replays(paired=False)

    def _assert_official_history_replays(self, *, paired):
        from research.chatgpt_dt_r1.test_official_inputs import OfficialInputTests
        from scripts import keirin_dt_r1_future_settle as settlement

        fixture = OfficialInputTests()
        fixture.setUp()
        historical_race = fixture.history(fixture.project())
        calls = []

        def arguments(payload, original, prediction_at):
            calls.append(prediction_at)
            self.assertEqual(payload['race_id'], self.rid)
            self.assertEqual(original['race_id'], self.rid)
            return dict(history_records=[historical_race], history_verifier=fixture.verifier)

        official_history = SimpleNamespace(arguments=arguments)
        report = self.produce(official_history=official_history)
        self.assertEqual(report['history_races'], 1)
        self.assertEqual(report['result_reads'], 0)
        manifest = self.manifest()
        entry = next(row for row in manifest['entries'] if row['state'] == self.api.READY)
        ciphertext = (self.output / entry['cipher']['file']).read_bytes()
        original = codec.decrypt_evidence(ciphertext, self.private)
        material = original['shared_material']
        expected_schema = self.api.PAIRED_HISTORY_MATERIAL_SCHEMA if paired else self.api.HISTORY_MATERIAL_SCHEMA
        self.assertEqual(material['schema'], expected_schema)
        self.assertEqual(material['history_status'], 'INDEPENDENTLY_VERIFIED')
        self.assertEqual(material['history_races'], 1)
        self.assertEqual(material['history_snapshot_sha256'], digest([historical_race]))
        self.assertEqual(original['feature_row']['result_rows'], [])
        self.assertEqual(self.reads, ['registry', 'original'])

        model, venues = self.api.load_frozen(ROOT)
        cold, _, _ = self.api._candidate(store=self.store, payload=self.payload,
            original=self.original, trained=model, venues=venues, private=self.private,
            client=object(), cache={}, clock=lambda: self.current)
        self.assertNotEqual(cold['feature_input_sha256'], original['feature_row']['feature_input_sha256'])
        if paired:
            self.assertEqual(material['no_history_control']['feature_input_sha256'], cold['feature_input_sha256'])
            self.assertEqual(material['no_history_control']['policy'], self.api.HISTORY_CONTROL_POLICY)
        else:
            self.assertNotIn('no_history_control', material)
        controls = {}
        with patch.object(settlement, 'OfficialHistory', return_value=official_history) as reader:
            replayed = settlement._forecast_from_original(entry, ciphertext, manifest,
                self.store, self.rid, self.private, model, venues, object(), {}, history_controls=controls)
        reader.assert_called_once_with(self.store, self.private)
        self.assertEqual(replayed, original['forecast'])
        if paired:
            self.assertEqual(set(controls), {self.rid})
            self.assertEqual(controls[self.rid]['input_sha256'], replayed['input_sha256'])
            self.assertEqual(controls[self.rid]['prediction_at'], replayed['prediction_at'])
            self.assertNotEqual(controls[self.rid]['feature_input_sha256'], replayed['feature_input_sha256'])
        else:
            self.assertEqual(controls, {})
        self.assertEqual(calls, [NOW.isoformat(), NOW.isoformat()])

    def test_repeated_producer_skips_a_previously_retained_timely_slot(self):
        accepted = self.api.slot(self.day, self.rid)
        report = self.produce(accepted_slots={accepted})
        self.assertEqual(report['registered_races'], 78)
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(self.reads, ['registry'])
        held = next(e for e in self.manifest()['entries'] if e['slot_sha256'] == accepted)
        self.assertEqual(held['reason'], 'PREVIOUS_T15_ORIGINAL_PRESERVED')
        self.assertIsNone(held['cipher'])

    def test_personal_history_trial_is_sealed_replayed_and_scored_only_with_verified_results(self):
        from research.chatgpt_dt_r1 import official_personal_history as profiles
        from research.chatgpt_dt_r1.test_official_inputs import OfficialInputTests
        from scripts import keirin_dt_r1_future_settle as settlement

        fixture = OfficialInputTests()
        fixture.setUp()
        historical_race = fixture.history(fixture.project())
        prior = SimpleNamespace(arguments=lambda *_: dict(history_records=[historical_race],
                                                         history_verifier=fixture.verifier))

        def profile(_, target, *, prediction_at):
            self.assertEqual(prediction_at, NOW.isoformat())
            return dict(status='READY', policy=profiles.POLICY, proof_sha256='e' * 64, events=[dict(
                identity_key=target['riders'][0]['identity_key'], race_id='203001059801', rank=1,
                field_size=7, source_sha256='f' * 64, published_at='2030-01-05T04:00:00+00:00')])

        with patch.object(profiles, 'profile_finishes', side_effect=profile):
            report = self.produce(official_history=prior, compare_personal_history=True)
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        self.assertEqual(self.reads, ['registry', 'original'])
        manifest = self.manifest()
        entry = next(row for row in manifest['entries'] if row['state'] == self.api.READY)
        ciphertext = (self.output / entry['cipher']['file']).read_bytes()
        saved = codec.decrypt_evidence(ciphertext, self.private)
        shared = saved['shared_material']
        self.assertEqual(shared['schema'], self.api.PERSONAL_STUDY_MATERIAL_SCHEMA)
        self.assertEqual(entry['bindings']['shared_material_sha256'], digest(shared))
        self.assertEqual(shared['frozen_material']['schema'], self.api.PAIRED_HISTORY_MATERIAL_SCHEMA)
        self.assertEqual(shared['personal_history_trial']['profile_proof_sha256'], 'e' * 64)
        self.assertNotIn('personal_history_trial', json.dumps(manifest))
        model, venues = self.api.load_frozen(ROOT)
        controls, pairs, holds = {}, {}, {}

        def replay():
            return settlement._forecast_from_original(entry, ciphertext, manifest, self.store,
                self.rid, self.private, model, venues, object(), {}, history_controls=controls,
                personal_pairs=pairs, personal_holds=holds)

        verified_result = dict(race_id=self.rid, day=self.day, result_status='VERIFIED_NORMAL',
                               top3=saved['forecast']['trifectas'][0]['cars'])
        with (patch.object(settlement, 'OfficialHistory', return_value=prior),
              patch.object(profiles, 'profile_finishes', side_effect=profile)):
            scored = settlement._score_registered(self.ids, self.day, manifest['entries'],
                [entry['slot_sha256']], {}, lambda *_: replay(),
                lambda rid: verified_result if rid == self.rid else dict(race_id=rid, day=self.day,
                    result_status='MISSING_SAVED_RESULT'), personal_pairs=pairs, personal_holds=holds)
        self.assertEqual(set(controls), {self.rid})
        self.assertEqual(set(pairs), {self.rid})
        self.assertFalse(holds)
        paired = scored['metrics']['paired_personal_history']
        self.assertEqual((paired['registered_day'], paired['retained_pairs'], paired['official_scorable_pairs']),
                         (78, 1, 1))
        self.assertEqual(paired['archive_seven']['trifecta']['1'], 1)
        self.assertNotIn('probability', str(paired))
        self.assertNotIn(self.rid, str(paired))

        cap = len(codec.seal_evidence(self.api.records.wire(dict(saved, shared_material=shared['frozen_material'])),
            self.public, self.day, entry['clocks']['seal_started_at']))
        self.assertLess(cap, len(ciphertext))
        self.output = self.root / 'bounded-personal'
        diagnostics = Counter()
        with (patch.object(profiles, 'profile_finishes', side_effect=profile),
              patch.object(self.api.capture_files, '_save_once', wraps=self.api.capture_files._save_once) as save):
            bounded = self.produce(official_history=prior, compare_personal_history=True,
                                   _ciphertext_byte_cap=cap, source_diagnostics=diagnostics)
        self.assertEqual(bounded['new_encrypted_forecasts'], 1)
        self.assertEqual(diagnostics, {'PERSONAL_STUDY_UPLOAD_BYTE_RESERVE': 1})
        small_entry = next(row for row in self.manifest()['entries'] if row['state'] == self.api.READY)
        self.assertEqual([call.args[0].name for call in save.call_args_list],
                         [small_entry['cipher']['file'], 'manifest.json'])
        small = codec.decrypt_evidence((self.output / small_entry['cipher']['file']).read_bytes(), self.private)
        self.assertEqual(small, dict(saved, shared_material=shared['frozen_material']))

        pairs.clear()
        with (patch.object(settlement, 'OfficialHistory', return_value=prior),
              patch.object(profiles, 'profile_finishes', return_value=dict(status='NO_AUTHENTICATED_PROFILE'))):
            self.assertEqual(replay(), saved['forecast'])
        self.assertFalse(pairs)
        self.assertEqual(holds, {self.rid: 'PERSONAL_STUDY_REPLAY_UNVERIFIED'})

        self.output = self.root / 'last-seconds-personal'
        self.current = datetime.fromisoformat(self.original_meta['cutoff_at']) - timedelta(seconds=901)
        with patch.object(profiles, 'profile_finishes') as attempted:
            near_seal = self.produce(official_history=prior, compare_personal_history=True,
                                     source_diagnostics=diagnostics)
        attempted.assert_not_called()
        self.assertEqual(near_seal['new_encrypted_forecasts'], 1)
        self.assertEqual(diagnostics['PERSONAL_STUDY_DEADLINE_RESERVE'], 1)

    def test_missing_personal_profile_preserves_the_original_and_history_control(self):
        from research.chatgpt_dt_r1.test_official_inputs import OfficialInputTests

        fixture = OfficialInputTests()
        fixture.setUp()
        historical_race = fixture.history(fixture.project())
        prior = SimpleNamespace(arguments=lambda *_: dict(history_records=[historical_race],
                                                         history_verifier=fixture.verifier))
        report = self.produce(official_history=prior, compare_personal_history=True)
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        entry = next(row for row in self.manifest()['entries'] if row['state'] == self.api.READY)
        saved = codec.decrypt_evidence((self.output / entry['cipher']['file']).read_bytes(), self.private)
        self.assertEqual(saved['shared_material']['schema'], self.api.PAIRED_HISTORY_MATERIAL_SCHEMA)

    def test_back_study_is_sealed_privately_with_the_existing_history_control(self):
        from research.chatgpt_dt_r1.test_back_official_shadow import BackOfficialShadowTests

        fixture = BackOfficialShadowTests()
        fixture.setUpClass()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        prior = SimpleNamespace(arguments=lambda *_: dict(history_records=[fixture.history],
                                                        history_verifier=fixture.official.verifier))
        with fixture.restored() as pair, patch.object(storage, 'PINNED_OWNER_SPKI_SHA256', self.pin):
            report = self.produce(official_history=prior, back_trial=pair)
            self.assertEqual(report['new_encrypted_forecasts'], 1)
            manifest = self.manifest()
            entry = next(row for row in manifest['entries'] if row['state'] == self.api.READY)
            saved = codec.decrypt_evidence((self.output / entry['cipher']['file']).read_bytes(), self.private)
        material = saved['shared_material']
        self.assertEqual(material['schema'], self.api.BACK_STUDY_MATERIAL_SCHEMA)
        self.assertIn('no_history_control', material)
        trial = material['back_study']
        self.assertEqual(trial['prediction_at'], entry['clocks']['input_at'])
        self.assertEqual(trial['input_sha256'], saved['forecast']['input_sha256'])
        self.assertEqual(trial['history']['history_races'], 1)
        self.assertEqual(set(trial['arms']), {'back_mixture', 'direct'})
        self.assertEqual(set(trial['arms']['back_mixture']), {
            'model_sha256', 'distribution_sha256', 'trifecta_top12', 'exacta_top2'})
        self.assertEqual(set(trial['back_leader_estimate']), {'estimate_sha256', 'observed'})
        self.assertFalse(trial['back_leader_estimate']['observed'])
        self.assertNotIn('back_study', json.dumps(manifest))

    def test_pdca_accepts_the_sealed_native_forecast_without_a_starters_alias(self):
        from scripts.keirin_dt_r1_future_settle import _placing_pdca

        self.produce()
        entry = next(e for e in self.manifest()['entries'] if e['state'] == self.api.READY)
        ciphertext = (self.output / entry['cipher']['file']).read_bytes()
        forecast = codec.decrypt_evidence(ciphertext, self.private)['forecast']
        self.assertNotIn('starters', forecast)
        top3 = forecast['trifectas'][0]['cars']
        report = _placing_pdca(self.rid, forecast, {'top3': top3}, entry)
        self.assertTrue(report['placing']['first_hit'])
        self.assertEqual(report['grade'], 'E')

    def test_source_replay_hold_identifies_cipher_read_without_exposing_error_text(self):
        read = self.store.read

        def blocked(meta, private):
            if meta['kind'] == 'original':
                raise ValueError('private provider response or rider identity')
            return read(meta, private)

        self.store.read = blocked
        diagnostics = Counter()
        report = self.produce(source_diagnostics=diagnostics)
        self.assertEqual(report['hold_reasons']['SOURCE_ADMISSION_UNVERIFIED'], 1)
        self.assertEqual(diagnostics, {'OFFICIAL_SOURCE_CIPHERTEXT_REPLAY_FAILED': 1})
        self.assertNotIn('source_diagnostics', report)
        self.assertNotIn('source_diagnostics', self.manifest()['summary'])

    def test_source_replay_hold_identifies_unavailable_actions_evidence(self):
        self.admit.side_effect = GitHubEvidenceError('GITHUB_EVIDENCE_UNAVAILABLE')
        diagnostics = Counter()
        report = self.produce(source_diagnostics=diagnostics)
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(report['hold_reasons']['SOURCE_ADMISSION_UNVERIFIED'], 1)
        self.assertEqual(diagnostics, {'GITHUB_EVIDENCE_UNAVAILABLE': 1})

    def test_source_replay_reports_only_allowlisted_details(self):
        def broken_admission(*args, **kwargs):
            kwargs['record_stage']('OFFICIAL_BASELINE_RECONSTRUCTION_FAILED')
            raise ValueError('OFFICIAL_SP_RECORD_ORIGINAL_SOURCE_OR_MODEL_CHANGED')

        self.admit.side_effect = broken_admission
        diagnostics = Counter()
        report = self.produce(source_diagnostics=diagnostics)
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(diagnostics, {'OFFICIAL_SP_RECORD_ORIGINAL_SOURCE_OR_MODEL_CHANGED': 1})
        self.assertEqual(self.api._source_failure('OFFICIAL_BASELINE_RECONSTRUCTION_FAILED',
            ValueError('private HTML or rider identity')), 'OFFICIAL_BASELINE_RECONSTRUCTION_FAILED')
        self.assertNotIn('source_diagnostics', self.manifest()['summary'])

    def test_registered_denominator_survives_missing_originals_and_results_are_never_read(self):
        report = self.produce()
        self.assertEqual(report['registered_races'], 78)
        self.assertEqual(report['saved_originals'], 1)
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        self.assertEqual(report['locally_saved_before_t15'], 1)
        self.assertEqual(report['held_races'], 77)
        self.assertEqual(report['hold_reasons'], {'SAVED_ORIGINAL_MISSING': 77})
        self.assertEqual(report['formal_three_way_races'], 0)
        self.assertEqual(report['independently_admitted_new_forecasts'], 0)
        self.assertEqual(report['history_races'], 0)
        self.assertEqual(report['confidence'], 'HOLD')
        self.assertFalse(report['production_promoted'])
        self.assertEqual(self.reads, ['registry', 'original'])
        self.assertEqual(self.admit.call_count, 2)
        manifest = self.manifest()
        self.assertEqual(len(manifest['entries']), 78)
        self.api.verify_output(self.output, expected_manifest_sha256=report['manifest_sha256'])
        entry, = [r for r in manifest['entries'] if r.get('cipher')]
        raw = (self.output / entry['cipher']['file']).read_bytes()
        private = codec.decrypt_evidence(raw, self.private)
        self.assertEqual(private['race_id'], self.rid)
        self.assertEqual(private['forecast']['model_sha256'], self.api.MODEL_SHA)
        self.assertEqual(private['forecast']['prediction_at'], NOW.isoformat())
        self.assertNotEqual(private['forecast']['prediction_at'], self.original['baseline']['generated_at'])
        self.assertEqual(private['feature_row']['history_evidence']['official_support']['status'], 'MISSING_HISTORY')
        self.assertEqual(len(private['feature_row']['feature_names']), 462)
        self.assertEqual(private['forecast']['confidence']['label'], 'HOLD')
        self.assertFalse(private['forecast']['forecast_original_independently_read_back'])
        self.assertEqual(private['feature_row']['result_rows'], [])
        shared = private['shared_material']
        self.assertTrue('source_projection' not in shared, 'Raw source must remain in its original archive')
        self.assertEqual(shared['source_projection_sha256'], digest(
            self.api.official_inputs.source_projection(self.payload, self.original)))
        self.assertEqual(shared['source_original_reference'], self.original_meta)
        public = json.dumps(manifest) + json.dumps(report) + raw.decode()
        for hidden in (self.rid, 'baseline_arguments', 'normalized_input', 'trifectas',
                       'official_registration_id', 'rank_probabilities', 'PRIVATE KEY'):
            self.assertNotIn(hidden, public)
        self.assertEqual({p.name for p in self.output.iterdir()}, {'manifest.json', entry['cipher']['file']})

    def test_official_cutoffs_and_race_id_ties_order_attempts_even_when_sources_fail(self):
        first, tied, later = self.ids[40], self.ids[60], self.ids[0]
        early_cutoff = NOW + timedelta(minutes=35)
        late_cutoff = NOW + timedelta(minutes=50)
        self.store.index['originals'] = {
            later: dict(self.original_meta, race_id=later, cutoff_at=late_cutoff.isoformat()),
            tied: dict(self.original_meta, race_id=tied, cutoff_at=early_cutoff.isoformat()),
            first: dict(self.original_meta, race_id=first,
                        cutoff_at=early_cutoff.astimezone(timezone(timedelta(hours=9))).isoformat()),
        }
        attempted, read = [], self.store.read

        def open_original(meta, private):
            if meta['kind'] == 'original':
                attempted.append(meta['race_id'])
                raise ValueError('synthetic source failure')
            return read(meta, private)

        self.store.read = open_original
        report = self.produce()
        self.assertEqual(attempted, [first, tied, later])
        self.assertEqual(report['registered_races'], 78)
        self.assertEqual(report['hold_reasons'], {'SOURCE_ADMISSION_UNVERIFIED': 3,
                                                  'SAVED_ORIGINAL_MISSING': 75})
        entries = self.manifest()['entries']
        self.assertEqual([row['slot_sha256'] for row in entries[:3]],
                         [self.api.slot(self.day, rid) for rid in (first, tied, later)])
        self.assertTrue(all(row['reason'] == 'SAVED_ORIGINAL_MISSING' for row in entries[3:]))

    def test_cipher_budget_defers_only_unwritten_members_and_preserves_all_78_slots(self):
        payload, original = second_race_original()
        other_rid = original['race_id']
        self.store.index['originals'][other_rid] = dict(self.original_meta, race_id=other_rid)
        read = self.store.read
        self.store.read = lambda meta, private: (
            deepcopy(payload) if meta.get('race_id') == other_rid else read(meta, private))
        self.admit.side_effect = lambda source, value, *a, **k: (
            deepcopy(original if value['race_id'] == other_rid else self.original), {'synthetic': True})

        reference = self.produce()
        self.assertEqual(reference['new_encrypted_forecasts'], 2)
        individual_sizes = [row['cipher']['bytes'] for row in self.manifest()['entries'] if row['cipher']]
        cap = max(individual_sizes)
        self.assertGreater(reference['cipher_bytes'], cap)

        self.output = self.root / 'bounded'
        with patch.object(self.api.capture_files, '_save_once', wraps=self.api.capture_files._save_once) as save:
            report = self.produce(_ciphertext_byte_cap=cap)

        self.assertEqual(report['registered_races'], 78)
        self.assertEqual(report['held_races'], 77)
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        self.assertEqual(report['source_admitted_races'], 2)
        self.assertLessEqual(report['cipher_bytes'], cap)
        self.assertEqual(report['hold_reasons'], {'UPLOAD_BYTE_BUDGET_EXHAUSTED': 1,
                                                  'SAVED_ORIGINAL_MISSING': 76})
        manifest = self.api.verify_output(self.output, expected_manifest_sha256=report['manifest_sha256'])
        self.assertEqual(len(manifest['entries']), 78)
        ready, deferred = manifest['entries'][:2]
        self.assertEqual(ready['slot_sha256'], self.api.slot(self.day, self.rid))
        self.assertEqual(deferred['slot_sha256'], self.api.slot(self.day, other_rid))
        self.assertEqual(deferred['reason'], 'UPLOAD_BYTE_BUDGET_EXHAUSTED')
        self.assertEqual((deferred['cipher'], deferred['clocks'], deferred['bindings']), (None, None, None))
        self.assertEqual([call.args[0].name for call in save.call_args_list],
                         [ready['cipher']['file'], 'manifest.json'])
        self.assertEqual({path.name for path in self.output.iterdir()}, {'manifest.json', ready['cipher']['file']})

    def test_reader_rejects_budget_deferral_that_already_has_ciphertext(self):
        self.produce()
        manifest = self.manifest()
        entry, = [row for row in manifest['entries'] if row['cipher']]
        entry.update(state='HOLD', reason='UPLOAD_BYTE_BUDGET_EXHAUSTED')
        summary = manifest['summary']
        summary.update(state='HOLD_DT_SHADOW_NO_TIMELY_LOCAL_ORIGINAL', locally_saved_before_t15=0,
                       held_races=78, hold_reasons={'SAVED_ORIGINAL_MISSING': 77,
                                                    'UPLOAD_BYTE_BUDGET_EXHAUSTED': 1})
        (self.output / 'manifest.json').write_bytes(codec._canonical(manifest))
        with self.assertRaisesRegex(ValueError, 'UPLOAD_BYTE_BUDGET_ENTRY'):
            self.api.verify_output(self.output)

    def test_private_cipher_cap_cannot_expand_archive_ceiling(self):
        with self.assertRaisesRegex(ValueError, 'INVALID_UPLOAD_BYTE_BUDGET'):
            self.produce(_ciphertext_byte_cap=MAX_ARCHIVE_BYTES)
        self.assertFalse(self.output.exists())

    def test_nine_riders_use_the_same_frozen_schema_and_compact_cipher_source_reference(self):
        self.payload, self.original = nine_rider_original()
        report = self.produce()
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        entry, = [r for r in self.manifest()['entries'] if r['cipher']]
        private = codec.decrypt_evidence((self.output / entry['cipher']['file']).read_bytes(), self.private)
        self.assertEqual(len(private['forecast']['riders']), 9)
        self.assertEqual(len(private['forecast']['trifectas']), 9 * 8 * 7)
        self.assertTrue('raw_bytes' not in json.dumps(private), 'Raw source bytes must not be duplicated')

    def test_late_original_holds_before_admission_and_keeps_all_registered_races(self):
        self.current = datetime.fromisoformat(self.original_meta['cutoff_at']) - timedelta(minutes=14)
        report = self.produce()
        self.assertEqual(report['registered_races'], report['held_races'])
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(report['hold_reasons']['PRE_PREDICTION_T15_MARGIN'], 1)
        self.admit.assert_not_called()
        self.assertEqual(self.reads, ['registry'])

    def test_actual_clock_after_save_can_invalidate_an_otherwise_good_forecast(self):
        save = self.api.capture_files._save_once
        def delayed(path, raw):
            save(path, raw)
            if str(path).endswith('.sealed.json'):
                self.current = datetime.fromisoformat(self.original_meta['cutoff_at']) - timedelta(seconds=899)
        with patch.object(self.api.capture_files, '_save_once', side_effect=delayed):
            report = self.produce()
        self.assertEqual(report['new_encrypted_forecasts'], 1)
        self.assertEqual(report['locally_saved_before_t15'], 0)
        self.assertEqual(report['held_races'], 78)
        self.assertEqual(report['hold_reasons']['POST_SAVE_T15_MARGIN'], 1)
        entry, = [r for r in self.manifest()['entries'] if r.get('cipher')]
        self.assertEqual(entry['state'], 'HOLD')
        self.api.verify_output(self.output, expected_manifest_sha256=report['manifest_sha256'])

    def test_model_computation_crossing_margin_holds_before_any_cipher_is_written(self):
        predict = self.api.forecast_row
        def delayed(*args, **kwargs):
            forecast = predict(*args, **kwargs)
            self.current = datetime.fromisoformat(self.original_meta['cutoff_at']) - timedelta(seconds=899)
            return forecast
        with patch.object(self.api, 'forecast_row', side_effect=delayed):
            report = self.produce()
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(report['hold_reasons']['POST_GENERATION_T15_MARGIN'], 1)

    def test_failed_independent_admission_never_echoes_private_exception(self):
        self.admit.side_effect = ValueError('PRIVATE_SOURCE_AND_RIDER_SECRET')
        report = self.produce()
        self.assertEqual(report['held_races'], 78)
        self.assertEqual(report['hold_reasons']['SOURCE_ADMISSION_UNVERIFIED'], 1)
        self.assertNotIn('PRIVATE_SOURCE', json.dumps(report) + json.dumps(self.manifest()))

    def test_reverification_rejects_a_changed_fresh_original(self):
        changed = deepcopy(self.original)
        changed['snapshot']['riders'][0]['athlete_id'] = '999998'
        self.admit.side_effect = [(deepcopy(self.original), {}), (changed, {})]
        report = self.produce()
        self.assertEqual(report['new_encrypted_forecasts'], 0)
        self.assertEqual(report['hold_reasons']['INPUT_PROJECTION_UNVERIFIED'], 1)

    def test_source_receipt_reuse_is_bound_to_the_full_request_and_archive_pin(self):
        remembered = {}
        verifier = self.api._source_verifier(self.store, self.payload, self.private, object(), {}, {},
            verified_source_receipts=remembered)
        packet = self.api.official_inputs.verification_payload(self.payload, self.original,
            prediction_at=NOW.isoformat())
        first = verifier(packet)
        self.assertEqual(verifier(packet), first)
        self.assertEqual(self.admit.call_count, 1)

        later = self.api.official_inputs.verification_payload(self.payload, self.original,
            prediction_at=(NOW + timedelta(seconds=1)).isoformat())
        self.assertNotEqual(verifier(later)['payload_sha256'], first['payload_sha256'])
        self.assertEqual(self.admit.call_count, 2)

        other_pin = SimpleNamespace(head='d' * 40)
        verify_at_other_pin = self.api._source_verifier(other_pin, self.payload, self.private, object(), {}, {},
            verified_source_receipts=remembered)
        self.assertNotEqual(verify_at_other_pin(packet)['receipt_sha256'], first['receipt_sha256'])
        self.assertEqual(self.admit.call_count, 3)

    def test_create_once_never_overwrites_an_existing_run(self):
        self.produce()
        before = {p.name: p.read_bytes() for p in self.output.iterdir()}
        with self.assertRaisesRegex(ValueError, 'OUTPUT_ALREADY_EXISTS'):
            self.produce()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.output.iterdir()})

    def test_reader_rejects_extra_plaintext_fields_and_cipher_or_denominator_tampering(self):
        report = self.produce()
        original = (self.output / 'manifest.json').read_bytes()
        for change in ('extra', 'count', 'cipher', 'state', 'scope_bool'):
            manifest = json.loads(original)
            if change == 'extra': manifest['raw_prediction'] = {'private': True}
            elif change == 'count': manifest['summary']['registered_races'] -= 1
            elif change == 'state': manifest['summary']['state'] = 'PRIVATE_INJECTED_SOURCE_TEXT'
            elif change == 'scope_bool': manifest['summary']['result_reads'] = False
            else: next(r for r in manifest['entries'] if r.get('cipher'))['cipher']['sha256'] = '0' * 64
            (self.output / 'manifest.json').write_bytes(codec._canonical(manifest))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.api.verify_output(self.output)
        (self.output / 'manifest.json').write_bytes(original)
        self.api.verify_output(self.output, expected_manifest_sha256=report['manifest_sha256'])

    def test_frozen_model_and_context_pins_are_checked_without_refitting(self):
        trained, venues = self.api.load_frozen(ROOT)
        self.assertEqual(trained.to_dict()['model_sha256'], self.api.MODEL_SHA)
        self.assertEqual(len(trained.feature_names), 462)
        self.assertEqual(len(venues.records), 43)
        with patch.object(self.api, 'MODEL_FILE_SHA', '0' * 64):
            with self.assertRaisesRegex(ValueError, 'FROZEN_MODEL_OR_CONTEXT_UNVERIFIED'):
                self.api.load_frozen(ROOT)

    def test_changed_inference_source_cannot_silently_run_the_old_model(self):
        clone = self.root / 'pinned-code'
        for relative in (self.api.MODEL_FILE, self.api.VENUE_FILE, *(
                'research/chatgpt_dt_r1/' + name for name in self.api.INFERENCE_SOURCES)):
            path = clone / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, path)
        (clone / 'research/chatgpt_dt_r1/features.py').write_text('changed code\n')
        with self.assertRaisesRegex(ValueError, 'FROZEN_MODEL_OR_CONTEXT_UNVERIFIED'):
            self.api.load_frozen(clone)

    def test_current_day_is_required_even_when_existing_study_guard_allows_history(self):
        self.current = NOW + timedelta(days=1)
        with self.assertRaisesRegex(ValueError, 'ACTUAL_JST_DAY_REQUIRED'):
            self.produce()
        self.assertFalse(self.output.exists())

    def test_registry_cannot_claim_availability_after_the_actual_run_clock(self):
        self.current = NOW - timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, 'REGISTRY_FROM_FUTURE'):
            self.produce()
        self.assertFalse(self.output.exists())

    def test_existing_main_manual_job_guard_runs_before_reads_or_output(self):
        for change in ({'GITHUB_REF': 'refs/heads/research'}, {'GITHUB_EVENT_NAME': 'schedule'},
                       {'GITHUB_JOB': 'contracts'}, {'GITHUB_REPOSITORY': 'fork/RACE-AI'}):
            with self.subTest(change=change), patch.dict(os.environ, {**self.env, **change}, clear=True), \
                    patch.object(self.api, 'produce_day') as produce, \
                    patch.object(self.api.continuation.pipeline, 'check_owner_private_key') as key:
                with self.assertRaises(ValueError):
                    self.api.run_future_shadow(repo=ROOT, private_root=self.root, output=self.output,
                        owner_public_pem=ROOT / 'test-public.pem', owner_private_pem=self.private,
                        day=self.day, clock=lambda: NOW)
                produce.assert_not_called(); key.assert_not_called()


if __name__ == '__main__':
    unittest.main()
