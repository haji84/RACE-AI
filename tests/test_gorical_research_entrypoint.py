"""Exercise the manual read-only research entry point without archive credentials."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import retained_phase_audit
from scripts import keirin_gorical


class RetainedPhaseEntrypointTests(TestCase):
    def test_default_study_pin_and_safe_aggregate_status(self):
        key = 'RACE_AI_KEIRIN_PRIVATE_RSA_PEM'
        for state, status in (('SCORED', 0), ('HELD_INCOMPLETE_COHORT', 2)):
            report = {'schema': 'GORICAL_RETAINED_VISUAL_PHASE_AUDIT_V1', 'state': state}
            with self.subTest(state=state):
                with (patch.object(retained_phase_audit, 'run_retained_phase_audit', return_value=report) as run,
                      patch.dict(os.environ, {key: 'fixture-only'}),
                      redirect_stdout(StringIO()) as output):
                    code = keirin_gorical.main(['retained-phase-audit', '--repo', '.', '--observations', 'fixed.json'])
                    self.assertNotIn(key, os.environ)
                self.assertEqual(code, status)
                self.assertEqual(json.loads(output.getvalue()), report)
                run.assert_called_once_with(
                    Path('.'), retained_phase_audit.INDEX, b'fixture-only', Path('fixed.json'))
