import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import keirin_gorione_watch as models
from scripts import keirin_official_sp_watchdog as watch


class GorioneDispatchTest(unittest.TestCase):
    def test_reconciled_stage_dispatches_at_most_once(self):
        day='2026-12-01'
        now=datetime(2026,12,1,0,0,tzinfo=timezone.utc)
        response={'schema':'test','action':'gorione-freeze','day_jst':day,
                  'workflow':'keirin-result-live.yml','head_sha':'a'*40,'decision_key':'b'*64,
                  'inputs':{'mode':'gorione-freeze','dossier_day':day,'dt_r1_blind_base_run':'100'}}
        requests=[]
        def request(args):
            requests.append(args)
            return b''
        with TemporaryDirectory() as folder, patch.object(models,'decide',return_value=response), \
                patch.object(watch,'main_head',return_value='a'*40):
            loaded=watch.track_gorione(request,now=now,clock=lambda:now,folder=Path(folder),dispatch=True)
            again=watch.track_gorione(request,now=now,clock=lambda:now,folder=Path(folder),dispatch=True)
        self.assertEqual(loaded['dispatch'],'REQUESTED')
        self.assertEqual(again['dispatch'],'HOLD_GORIONE_ATTEMPT_RECORDED')
        self.assertEqual(len(requests),1)
        self.assertIn('dt_r1_blind_base_run=100',requests[0])
        self.assertIn('dossier_day='+day,requests[0])

    def test_read_only_hold_never_attempts_dispatch(self):
        now=datetime(2026,12,1,0,0,tzinfo=timezone.utc)
        with TemporaryDirectory() as folder, patch.object(models,'decide',
                return_value={'action':'HOLD','reason':'HOLD_OFFICIAL_ORIGINALS'}):
            result=watch.track_gorione(lambda args:self.fail('unexpected dispatch'),now=now,clock=lambda:now,
                                       folder=Path(folder),dispatch=True)
            self.assertFalse(list(Path(folder).glob('*.json')))
        self.assertEqual(result['current']['action'],'HOLD')


if __name__=='__main__':
    unittest.main()
