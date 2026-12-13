from datetime import date
import unittest

from race_ai.gorical import model, opening_study as study


def row(day, number=1, marker=1, *, incident=False, sex="male", status="scorable"):
    rid = day.replace("-", "") + f"74{number:02d}"
    positions = {"INITIAL": {"cars": [marker], "source": "result_S_marker"},
                 "FINAL_BACK": {"cars": [2], "source": "result_B_marker"}}
    riders = [dict(car=car, registration=str(10000 + car), started=True, finish_rank=car,
                   result_incident=incident and car == 4) for car in range(1, 5)]
    return study.parse_race(dict(race_id=rid, race_date=day, riders=riders, result_state="resolved",
                                 checkpoints=positions, winners=[1], published_line_groups=[[1, 2], [3, 4]]),
                            dict(sex=sex, race_class="A2", meeting_grade="F2", race_status=status,
                                 source_sha256="a" * 64))


class OpeningStudyTest(unittest.TestCase):
    def test_results_marker_is_never_admitted_as_observed_initial_order(self):
        race = row("2025-11-01")
        self.assertEqual(race.markers["S"], 1)
        self.assertFalse(race.observed_initial)
        incident = row("2025-11-01", incident=True)
        self.assertIsNone(incident.finish)
        self.assertEqual(incident.podium, (1, 2, 3))
        self.assertEqual(row("2025-11-01", sex="female").sex, "female")

    def test_fixed_fit_history_does_not_change_when_holdout_outcome_changes(self):
        fit = [row("2025-10-01"), row("2025-11-01"), row("2025-12-01", marker=2)]
        tune = [row("2026-01-02", marker=2)]
        test = row("2026-07-01")
        one = study.fit_models(fit, tune)
        two = study.fit_models(fit, tune)
        self.assertEqual(one.probabilities(test, "B"),
                         two.probabilities(row("2026-07-01", marker=4), "B"))
        self.assertGreater(one.probabilities(test, "B")["1"], one.probabilities(test, "B")["4"])
        self.assertEqual(study.Window().assign(date(2025, 12, 5)), "fit")
        self.assertEqual(study.Window().assign(date(2025, 12, 6)), "tune")
        self.assertEqual(study.Window().assign(date(2026, 6, 6)), "test")

    def test_paired_adapter_control_matches_gorical_default(self):
        race = row("2026-07-01")
        history = [study.history_row(row("2025-12-01"))]
        config = model.SimulationConfig(trials=32, max_trials=32)
        priors = {"1": .97, "2": .01, "3": .01, "4": .01}
        control, prior = study.simulate_pair(race, history, priors, config)
        expected = model.predict(study.card_for(race), history, config=config, seed=study.seed_for(race.race_id))
        self.assertEqual(control["trifecta"], expected["trifecta"])
        self.assertEqual(control["phases"]["INITIAL"], expected["phases"]["INITIAL"]["leader"])
        self.assertGreater(prior["phases"]["INITIAL"]["1"], .85)
        self.assertEqual(sum(prior["top3"].values()), 3.0)

    def test_equal_marker_probabilities_do_not_reward_the_smallest_car_number(self):
        odds = dict.fromkeys(("1", "2", "3", "4"), .25)
        self.assertEqual(study._marker_metrics(odds, 4)["hit1"], .25)
        self.assertEqual(study._marker_metrics(odds, 1)["hit3"], .75)

    def test_untrusted_census_result_is_never_fitted_or_scored(self):
        held = row("2025-11-01", status="held")
        self.assertEqual(held.markers["S"], 1)
        self.assertIsNone(held.finish)
        self.assertIsNone(held.podium)
        self.assertFalse(study.fit_models([held], []).car)
