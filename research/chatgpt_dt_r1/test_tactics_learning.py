from math import fsum
import unittest

from research.chatgpt_dt_r1 import tactics_learning as tactics
from research.chatgpt_dt_r1.archive_rider_profile import archived_profile_target
from research.chatgpt_dt_r1.tactics_report import attributed_actions, report_sections
from research.chatgpt_dt_r1.test_archive_rider_profile import card


class TacticsReportTest(unittest.TestCase):
    def test_report_rejects_preview_and_requires_photo_date_and_race(self):
        html = ('<article><h2>＜３Ｒ＞</h2><img src="images/20250503_3Rfixture.jpg" alt="試験一選手">'
                '<div class="text">試験一が打鐘でカマシた。<br>「赤板から突っ張るつもり」</div>'
                '<h2>＜４Ｒ＞</h2><img src="images/20250503_5R_fixture.jpg"><div class="text">試験二。</div>'
                '<h2>２日目</h2><h2>＜５Ｒ＞</h2><img src="images/20250504_5Rfixture.jpg">'
                '<div class="text">試験一が突っ張った。</div></article>')
        section, = report_sections(html)
        self.assertEqual((section.race_number, section.day), (3,'2025-05-03'))
        self.assertEqual(attributed_actions(section.text, {'試験一':1}), ((1,'KAMASHI','BELL'),))

    def test_distinguishes_subject_target_plan_and_reaction(self):
        text = ('赤板で試験一が試験二を突っ張った。試験二のカマシに続いた試験三。'
                '試験三は試験一のカマシを警戒。試験三がまくりを狙う。'
                '打鐘でカマシたのは試験二。')
        events = attributed_actions(text, {'試験一':1,'試験二':2,'試験三':3})
        self.assertEqual(events, ((1,'TSUPPARI','RED_BOARD'), (2,'KAMASHI','BELL')))

    def test_feint_does_not_count_and_timing_stays_unobserved_on_completion(self):
        text = ('赤板で試験三が前へ上がると、試験一が試験三を突っ張った。'
                '試験二は打鐘で突っ張る素振り。試験三が最終ホームでカマシ切った。'
                '試験三が打鐘で前へ出たあと、カマシで襲った試験二が出切った。')
        self.assertEqual(attributed_actions(text, {'試験一':1,'試験二':2,'試験三':3}),
                         ((1,'TSUPPARI',''), (2,'KAMASHI',''), (3,'KAMASHI','')))


class TacticsLearningTest(unittest.TestCase):
    def test_time_split_and_joint_event_probabilities(self):
        def row(day, car, tactic, phase):
            target=archived_profile_target(card(day), [])
            return dict(target, events=[dict(car=car,kind=tactic,phase=phase)])
        training=[row('2025-12-10',1,'KAMASHI','BELL'),row('2025-12-11',2,'TSUPPARI','RED_BOARD'),
                  row('2025-12-12',1,'KAMASHI','BELL'),row('2025-12-13',3,'TSUPPARI','RED_BOARD')]
        target=row('2026-01-03',1,'KAMASHI','BELL')
        with self.assertRaisesRegex(ValueError, 'TACTICS_FIT_TIME_BOUNDARY'):
            tactics.fit(training+[target],before='2026-01-01',min_count=1)
        model=tactics.fit(training,before='2026-01-01',min_count=1)
        forecasts=tactics.forecast(model,target)
        self.assertEqual(len(forecasts),8)
        self.assertAlmostEqual(fsum(r['probability'] for r in forecasts),1.)
        for item in forecasts:
            self.assertAlmostEqual(fsum(item['phase_probabilities'].values()),1.)
        results=tactics.score(model,[target])
        self.assertEqual(results['events'],1)
        self.assertEqual(results['timed_events'],1)
