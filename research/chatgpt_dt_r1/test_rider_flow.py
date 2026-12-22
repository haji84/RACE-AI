from math import fsum
import unittest

from research.chatgpt_dt_r1 import movement_finish, rider_flow, tactics_learning
from research.chatgpt_dt_r1.archive_rider_profile import archived_profile_target
from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256
from research.chatgpt_dt_r1.model import RankModel
from research.chatgpt_dt_r1.test_archive_rider_profile import card


class RiderFlowTest(unittest.TestCase):
    def test_result_and_source_scope_stay_separate_by_rider(self):
        original=card('2025-11-01')
        actual=card('2025-11-01',[2,1,4,3])
        actual['archive_personal_result']=dict(source_sha256=PINNED_SOURCE_SHA256['keirin.db'],
                                              s_car=None,b_car=1)
        article=dict(race_id=original['race_id'],day=original['day'],
                     source_url='https://keirin.jp/example',source_sha256='1'*64,
                     events=[dict(car=2,kind='KAMASHI',phase='BELL')])
        video=dict(race_id=original['race_id'],car=4,target_car=2,task='follow',value='held',
                   start_ms=400,end_ms=500,scope='clip',media_sha256='2'*64,review_sha256='3'*64)
        flow=rider_flow.project(original,actual,report=article,reviewed=[video])
        riders={r['car']:r for r in flow['riders']}
        self.assertEqual([riders[i]['placement'] for i in (1,2,3,4)],[2,1,4,3])
        self.assertEqual(riders[1]['events'][0]['source'],'official_result_checkpoint')
        self.assertEqual(riders[2]['events'][0]['phase'],'BELL')
        self.assertEqual(riders[3]['movement_coverage'],'UNOBSERVED')
        self.assertEqual(riders[4]['events'][0]['target_car'],2)
        self.assertEqual(riders[4]['events'][0]['interval_ms'],[400,500])
        self.assertEqual(movement_finish.observed_moves(flow),article['events'])
        exported={(s['car'],s['placement'],s['observation']['kind']) for s in rider_flow.labelled_events(flow)}
        self.assertIn((4,3,'follow'),exported)
        self.assertNotIn(3,{s[0] for s in exported})

    def test_named_reviewed_video_can_supply_an_explicit_tactical_label(self):
        original=card('2025-11-01')
        actual=card('2025-11-01',[2,1,4,3])
        video=dict(race_id=original['race_id'],car=4,target_car=2,task='tactic',value='TOBITSUKI',
                   observed_phase='BELL', start_ms=400,end_ms=500,scope='clip',
                   media_sha256='2'*64,review_sha256='3'*64)
        flow=rider_flow.project(original,actual,reviewed=[video])
        self.assertEqual(movement_finish.observed_moves(flow),
                         [dict(car=4,kind='TOBITSUKI',phase='BELL')])

    def test_rejects_unmatched_race_and_impossible_reviewed_identity(self):
        original=card('2025-11-02')
        with self.assertRaisesRegex(ValueError,'MOVEMENT_RESULT_CARD_MISMATCH'):
            rider_flow.project(original,card('2025-11-03',[1,2,3,4]))
        with self.assertRaisesRegex(ValueError,'MOVEMENT_ACTOR_OUTSIDE_ROSTER'):
            rider_flow.project(original,card('2025-11-02',[1,2,3,4]),reviewed=[{'car':9}])

    def test_assumed_move_features_and_unobserved_result_are_separate(self):
        original=archived_profile_target(card('2026-01-03'),[])
        observed=[dict(car=1,kind='TSUPPARI',phase='RED_BOARD')]
        reference=movement_finish.condition(original,observed)
        result=movement_finish.condition(dict(original,top3=[4,2,1]),observed)
        self.assertEqual(reference['feature_input_sha256'],result['feature_input_sha256'])
        names=reference['feature_names']
        self.assertEqual(reference['features'][0,names.index('move_actor_tsuppari')],1.)
        self.assertEqual(reference['features'][1,names.index('move_same_line_ahead')],1.)
        self.assertEqual(reference['features'][3,names.index('move_other_line')],1.)

    def test_mixture_normalization_and_time_boundary(self):
        before='2026-01-01'
        training=[]
        for day,kind,car in (('2025-12-10','KAMASHI',1),('2025-12-11','TSUPPARI',2)):
            row=archived_profile_target(card(day),[])
            training.append(dict(row,events=[dict(car=car,kind=kind,phase=None)]))
        tactic=tactics_learning.fit(training,before=before,min_count=1)
        ranker=RankModel.zero(movement_finish.LAYOUT)
        ranker.fit_meta['training_last_day']='2025-12-31'
        arms={arm:ranker for arm in ('control','conditional')}
        with self.assertRaisesRegex(ValueError,'MOVEMENT_FINISH_FORECAST_TRAINING_BOUNDARY'):
            movement_finish.forecast(arms,tactic,training[-1])
        future=archived_profile_target(card('2026-01-03'),[])
        result=movement_finish.forecast(arms,tactic,future)
        for law in result.values():
            self.assertEqual(len(law),24)
            self.assertAlmostEqual(fsum(p['probability'] for p in law),1.)
