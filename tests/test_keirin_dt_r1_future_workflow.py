"""Guard future evidence modes at the existing main/manual job boundary."""
from pathlib import Path
from types import SimpleNamespace as NS
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODES = ('dt-r1-shadow', 'dt-r1-readback', 'dt-r1-settle', 'dt-r1-retain',
         'dt-r1-official-holdout', 'dt-r1-official-residual-holdout',
         'dt-r1-official-back-third-audit', 'dt-r1-official-back-third-freeze', 'dt-r1-official-back-third-rescore',
         'dt-r1-order-shadow', 'dt-r1-order-readback', 'dt-r1-order-retain', 'dt-r1-order-settle',
         'dt-r1-order-half-lap-settle', 'codex-shadow', 'codex-readback', 'codex-retain', 'codex-settle')
HOLDOUT_BRANCH = 'if [[ "$RESULT_MODE" == dt-r1-official-holdout ||'


class FutureWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / '.github/workflows/keirin-result-live.yml').read_text()
        self.job = self.text.split('  observe-results:\n', 1)[1].split('  publish-rider-dossiers:\n', 1)[0]

    def test_new_manual_modes_cannot_bypass_main_repository_and_required_tests(self):
        expression = self.job.split('    if: >-\n', 1)[1].split('    runs-on:', 1)[0]
        expression = ' '.join(expression.split()).replace('&&', ' and ').replace('||', ' or ')
        expression = expression.replace('!cancelled()', 'not cancelled()')
        for mode in MODES:
            for changes, wanted in [({}, True), ({'ref': 'refs/heads/research'}, False),
                    ({'repo': 'fork/RACE-AI'}, False), ({'repo_id': '0'}, False),
                    ({'event': 'pull_request'}, False), ({'event': 'push'}, False),
                    ({'tests': 'failure'}, False), ({'prefix': 'external'}, False),
                    ({'cancelled': True}, False)]:
                values = dict(ref='refs/heads/main', repo='haji84/RACE-AI', repo_id='1416489937',
                    event='workflow_dispatch', tests='success', prefix='', cancelled=False)
                values.update(changes)
                context = dict(github=NS(ref=values['ref'], repository=values['repo'],
                    repository_id=values['repo_id'], event_name=values['event']), inputs=NS(mode=mode),
                    needs=NS(tests=NS(result=values['tests'])), vars=NS(RACE_AI_AB_SOURCE_S3_PREFIX=values['prefix']),
                    always=lambda: True, cancelled=lambda: values['cancelled'])
                with self.subTest(mode=mode, changes=changes):
                    self.assertEqual(bool(eval(expression, {'__builtins__': {}}, context)), wanted)

    def test_new_modes_exit_before_provider_poll_and_reuse_existing_secret_scope(self):
        self.assertEqual(self.job.count('secrets.RACE_AI_KEIRIN_PRIVATE_RSA_PEM'), 1)
        self.assertNotIn('id-token:', self.text)
        for mode in MODES:
            self.assertIn(mode, self.text.split('  schedule:', 1)[0])
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-shadow')
        end = self.job.index('python -m pip install --disable-pip-version-check \'cryptography>=44,<48\'', start)
        branch = self.job[start:end]
        self.assertIn('exit 0', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM', branch)
        self.assertIn('scripts.keirin_dt_r1_future_readback', branch)

    def test_settlement_is_manual_source_free_and_uses_existing_secret_scope(self):
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle')
        end = self.job.index('if [[ "$RESULT_MODE" = dt-r1-shadow', start)
        branch = self.job[start:end]
        self.assertIn('scripts.keirin_dt_r1_future_settle', branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM -u GITHUB_TOKEN', branch)
        self.assertIn('exit 0', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)

    def test_probability_audit_is_an_explicit_exact_settlement_pin_and_uploads_only_ciphertext(self):
        self.assertIn('dt_r1_probability_archive:', self.text.split('  schedule:', 1)[0])
        self.assertIn('DT_R1_PROBABILITY_ARCHIVE: ${{ inputs.dt_r1_probability_archive }}', self.job)
        archive_gate = self.job.split('if [ -n "${DT_R1_PROBABILITY_ARCHIVE:-}" ]; then', 1)[1].split(
            'if [ "$DT_R1_PROBABILITY_PRIMARY_ONLY" = true ]; then', 1)[0]
        self.assertIn('[[ "$DT_R1_PROBABILITY_ARCHIVE" =~ ^[0-9a-f]{40}$ ]]', archive_gate)
        self.assertIn('dt-r1-exact-settle|dt-r1-shadow)', archive_gate)
        self.assertIn('dt-r1-official-line-relationship-rescore|dt-r1-official-back-third-rescore)', archive_gate)
        self.assertIn('.inputs.dt_r1_prospective_result_sha', archive_gate)
        self.assertIn('.inputs.dt_r1_readback_run', archive_gate)
        self.assertIn('--probability-audit-archive "$DT_R1_PROBABILITY_ARCHIVE"', self.job)
        setup = ' '.join(self.job.split('python-version: >-', 1)[1].split('- name:', 1)[0].split())
        self.assertIn("(inputs.mode == 'dt-r1-exact-settle' && inputs.dossier_day == '2026-11-30' && "
                      "inputs.dt_r1_probability_primary_only)) && '3.12.16'", setup)
        step = self.job.split('Retain only the encrypted fixed-one probability audit', 1)[1].split('- name:', 1)[0]
        self.assertIn('if: success()', step)
        self.assertIn("github.event_name == 'workflow_dispatch'", step)
        self.assertIn("inputs.mode == 'dt-r1-exact-settle'", step)
        self.assertIn('safe/dt-r1-fixed-one-probability.sealed.json', step)
        self.assertNotIn('/private/', step)

    def test_third_place_trial_routes_only_to_the_existing_protected_runner(self):
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-official-line-relationship-*')
        end = self.job.index('if [[ "$RESULT_MODE" = dt-r1-official-back-auxiliary-freeze', start)
        branch = self.job[start:end]
        self.assertIn('relationship_args+=(--comparison back-third)', branch)
        self.assertIn('scripts.keirin_dt_r1_line_relationship_prospective', branch)
        self.assertIn('--readback-run "$readback_run" --score-output', branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM -u GITHUB_TOKEN', branch)
        self.assertIn('exit 0', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)
        retain = self.job.split('Retain encrypted DT-R1 day forecasts', 1)[1].split('- name:', 1)[0]
        self.assertIn("inputs.mode == 'dt-r1-official-back-third-freeze'", retain)
        self.assertIn("inputs.mode == 'dt-r1-official-back-third-rescore'", retain)
        self.assertIn("inputs.dt_r1_readback_run != ''", retain)
        self.assertNotIn("inputs.mode == 'dt-r1-official-back-third-audit'", retain)
        self.assertIn('safe/dt-r1-blind-day.sealed.json', retain)

    def test_coverage_audit_reads_saved_registries_only_in_a_manual_run(self):
        self.assertIn('dt-r1-official-coverage-audit', self.text.split('  schedule:', 1)[0])
        selector = self.job.split('    runs-on:', 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch'", selector)
        self.assertIn("inputs.mode == 'dt-r1-official-coverage-audit'", selector)
        branch = self.job.split('if [ "$RESULT_MODE" = dt-r1-official-coverage-audit ]; then', 1)[1].split(
            '          fi', 1)[0]
        self.assertIn('python -m scripts.keirin_dt_r1_coverage_audit', branch)
        self.assertIn('--day "$DOSSIER_DAY"', branch)
        self.assertIn('exit 0', branch)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)

    def test_fixed_one_rollup_returns_before_provider_or_result_publication(self):
        self.assertIn('dt-r1-probability-rollup', self.text.split('  schedule:', 1)[0])
        selector = self.job.split('    runs-on:', 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch'", selector)
        self.assertIn("inputs.mode == 'dt-r1-probability-rollup'", selector)
        branch = self.job.split('if [ "$RESULT_MODE" = dt-r1-probability-rollup ]; then', 1)[1].split('\n          fi', 1)[0]
        self.assertIn('python -m scripts.keirin_dt_r1_probability_rollup', branch)
        self.assertIn('tee "$root/safe/summary.json" "$GITHUB_STEP_SUMMARY"', branch)
        self.assertIn('exit 0', branch)
        self.assertNotIn('RACE_AI_KEIRIN_OFFICIAL_SOURCE_ENABLED', branch)
        self.assertIn('[[ "$DT_R1_PROBABILITY_PAYOUTS" == true ]]', branch)
        self.assertIn('rollup_args+=(--official-payouts)', branch)
        self.assertIn('"${rollup_args[@]}"', branch)

    def test_personal_study_is_opt_in_for_protected_shadow_and_retrospective_settlement(self):
        self.assertIn('dt_r1_compare_personal:', self.text.split('  schedule:', 1)[0])
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle')
        end = self.job.index(HOLDOUT_BRANCH, start)
        self.assertEqual(self.job.count('--compare-personal-history'), 2)
        branch = self.job[start:end]
        self.assertIn('if [[ "$DT_R1_COMPARE_PERSONAL" == true ]]; then', branch)
        self.assertIn('[[ -n "$DOSSIER_DAY" ]]', branch)
        self.assertIn('day_arg+=(--compare-personal-history)', branch)
        shadow_start = self.job.index('if [ "$RESULT_MODE" = dt-r1-shadow ]; then')
        shadow_end = self.job.index('python -m scripts.keirin_dt_r1_future_shadow', shadow_start)
        self.assertIn('[[ -n "$DOSSIER_DAY" ]]', self.job[shadow_start:shadow_end])
        self.assertIn('if [[ "$DT_R1_COMPARE_PERSONAL" == true ]]; then', self.job[shadow_start:shadow_end])
        self.assertIn('dt_shadow_args+=(--compare-personal-history)', self.job[shadow_start:shadow_end])

    def test_order_half_lap_is_manual_research_on_an_explicit_retained_batch(self):
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle')
        end = self.job.index(HOLDOUT_BRANCH, start)
        branch = self.job[start:end]
        self.assertIn('|| "$RESULT_MODE" = dt-r1-order-half-lap-settle', branch)
        self.assertIn('[[ -n "$DOSSIER_DAY" && "$DT_R1_COMPARE_PERSONAL" != true ]]', branch)
        self.assertIn('day_arg+=(--order-only-producer "$producer_run")', branch)
        self.assertIn('if [ "$RESULT_MODE" = dt-r1-order-half-lap-settle ]; then\n'
                      '                day_arg+=(--compare-order-half-lap)', branch)
        self.assertEqual(self.job.count('--compare-order-half-lap'), 1)
        self.assertNotIn('scripts.keirin_result_watch', branch)

    def test_blind_day_is_manual_and_only_uploads_sealed_full_forecasts(self):
        self.assertIn('dt-r1-official-blind-day', self.text.split('  schedule:', 1)[0])
        self.assertIn("inputs.mode == 'dt-r1-official-blind-day'", self.text)
        self.assertIn("inputs.mode == 'dt-r1-official-blind-rescore'", self.text)
        self.assertIn("inputs.mode == 'dt-r1-official-tactics-audit'", self.text)
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-official-blind-day')
        branch = self.job[start:self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle', start)]
        self.assertIn('[[ "$DOSSIER_DAY" =~', branch)
        self.assertIn('scripts.keirin_dt_r1_blind_day', branch)
        self.assertIn('--cipher-output "$root/safe/dt-r1-blind-day.sealed.json"', branch)
        self.assertIn('--rescore-producer "$producer_run"', branch)
        self.assertIn('--audit-tactics-producer "$producer_run"', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        upload = self.text.split('Retain encrypted DT-R1 day forecasts', 1)[1]
        self.assertIn("inputs.mode == 'dt-r1-official-blind-day'", upload.split('        uses:', 1)[0])
        self.assertIn('safe/dt-r1-blind-day.sealed.json', upload)

    def test_prospective_baseline_cannot_inherit_result_loading_or_upload_on_hold(self):
        options = self.text.split('  schedule:', 1)[0]
        self.assertIn('dt-r1-official-prospective-base', options)
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-official-blind-day')
        branch = self.job[start:self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle', start)]
        self.assertIn('dt-r1-official-prospective-base)', branch)
        self.assertIn('--prospective-baseline --cipher-output "$root/safe/dt-r1-blind-day.sealed.json"', branch)
        upload = self.text.split('Retain encrypted DT-R1 day forecasts', 1)[1].split('        uses:', 1)[0]
        self.assertIn("(success() && inputs.mode == 'dt-r1-official-prospective-base')", upload)

    def test_order_numerics_is_manual_and_targets_a_retained_producer(self):
        options = self.text.split('  schedule:', 1)[0]
        self.assertIn('dt-r1-order-numerics', options)
        self.assertIn("inputs.mode == 'dt-r1-order-numerics'", self.text)
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle')
        branch = self.job[start:self.job.index(HOLDOUT_BRANCH, start)]
        self.assertIn('|| "$RESULT_MODE" = dt-r1-order-numerics', branch)
        self.assertIn('day_arg+=(--order-only-producer "$producer_run")', branch)
        self.assertIn('elif [ "$RESULT_MODE" = dt-r1-order-numerics ]; then\n'
                      '                day_arg+=(--diagnose-order-numerics)', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)

    def test_order_half_lap_pair_uses_the_existing_protected_cipher_lifecycle(self):
        options = self.text.split('  schedule:', 1)[0]
        self.assertIn('dt-r1-order-half-lap-shadow', options)
        self.assertIn('dt-r1-order-half-lap-prospective-settle', options)
        self.assertIn("inputs.mode == 'dt-r1-order-half-lap-shadow'", self.text)
        self.assertIn("inputs.mode == 'dt-r1-order-half-lap-prospective-settle'", self.text)
        self.assertIn('model_args+=(--seal-order-half-lap)', self.job)
        self.assertIn('day_arg+=(--settle-prospective-order-half-lap)', self.job)
        artifact = self.text.split('Retain the separately sealed DT-R1 order-only research forecasts', 1)[1]
        self.assertIn("inputs.mode == 'dt-r1-order-half-lap-shadow'", artifact)
        self.assertIn('keirin-dt-r1-order-only-future-cipher-', artifact)

    def test_earlier_holdout_batch_is_distinct_from_the_single_day_argument(self):
        start = self.job.index(HOLDOUT_BRANCH)
        end = self.job.index('if [[ "$RESULT_MODE" = dt-r1-retain', start)
        branch = self.job[start:end]
        self.assertEqual(self.job.count('--earlier-batch'), 1)
        self.assertIn('if [[ "$DT_R1_EARLIER_HOLDOUT" == true ]]; then', branch)
        self.assertIn('[[ -z "$DOSSIER_DAY" ]]', branch)
        self.assertIn('holdout_args+=(--earlier-batch)', branch)

    def test_residual_holdout_loads_only_the_fixed_pair_in_owner_job(self):
        start = self.job.index(HOLDOUT_BRANCH)
        end = self.job.index('if [[ "$RESULT_MODE" = dt-r1-retain', start)
        branch = self.job[start:end]
        self.assertIn('[[ -z "$DOSSIER_DAY" && "$DT_R1_EARLIER_HOLDOUT" != true ]]', branch)
        self.assertIn('holdout_args+=(--winner-residual)', branch)
        self.assertIn("extra_deps+=('lightgbm==4.6.0')", branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM -u GITHUB_TOKEN', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)

    def test_retention_asks_for_an_independent_run_and_uses_no_private_key(self):
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-retain')
        end = self.job.index('if [[ "$RESULT_MODE" = dt-r1-shadow', start)
        branch = self.job[start:end]
        self.assertIn('dt_r1_readback_run', branch)
        self.assertIn('env -u RACE_AI_KEIRIN_PRIVATE_RSA_PEM', branch)
        self.assertIn('scripts.keirin_dt_r1_future_retain', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        self.assertIn('exit 0', branch)

    def test_only_encrypted_producer_bundle_is_added_to_public_uploads(self):
        artifact = self.job.split('name: keirin-dt-r1-future-cipher-${{ github.run_id }}', 1)[1]
        self.assertIn('/safe/dt-future-cipher/', artifact.split('retention-days:', 1)[0])
        self.assertIn("inputs.mode == 'dt-r1-shadow'", self.job)
        self.assertIn('rm -rf -- "$root"', self.job)
        research = (ROOT / '.github/workflows/keirin-chatgpt-dt-r1.yml').read_text()
        self.assertIn('tests.test_keirin_dt_r1_future_shadow', research)
        self.assertIn('tests.test_keirin_dt_r1_future_readback', research)

    def test_codex_producer_links_the_prior_dt_source_and_has_its_own_cipher_artifact(self):
        start = self.job.index('if [ "$RESULT_MODE" = codex-shadow ]; then')
        end = self.job.index('exit 0', start)
        branch = self.job[start:end]
        self.assertIn('scripts.keirin_dt_r1_future_shadow', branch)
        self.assertIn('--dt-producer-run "$producer_run"', branch)
        self.assertIn('/safe/codex-future-cipher', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)
        artifact = self.job.split('name: keirin-codex-future-cipher-${{ github.run_id }}', 1)[1]
        self.assertIn('/safe/codex-future-cipher/', artifact.split('retention-days:', 1)[0])

    def test_codex_settle_reuses_the_source_free_job_and_requires_the_explicit_day(self):
        start = self.job.index('if [[ "$RESULT_MODE" = dt-r1-settle')
        end = self.job.index(HOLDOUT_BRANCH, start)
        branch = self.job[start:end]
        self.assertIn("extra_deps+=('lightgbm==4.6.0')", branch)
        self.assertIn('if [ "$RESULT_MODE" = codex-settle ]; then\n              [[ -n "$DOSSIER_DAY" ]]', branch)
        self.assertIn('day_arg+=(--compare-codex)', branch)
        self.assertNotIn('scripts.keirin_result_watch', branch)


if __name__ == '__main__':
    unittest.main()
