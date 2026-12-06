"""Registration and independent input checks for the prospective two-layout study."""

from itertools import permutations
import json
import subprocess
import sys

from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, checked_day, checked_sha, clock, digest

from .evolution import MIN_TUNE_DAYS, MIN_TUNE_RACES
from .model import SimulationConfig, _card, _sha, predict
from .official import T15
from .replay import race_metrics


MAX_TRIAL_PAIRS_PER_RUN = 2
CONTEST_PROCESS_SECONDS = 5
REGISTRATION = dict(
    schema='GORICAL_PROSPECTIVE_OFFICIAL_CONTEST_STUDY_V1',
    first_day='2026-12-07', last_day='2027-02-07',
    admission='OFFICIAL_SAME_SECOND_POSITION_TWO_RIDERS_7_OR_9_CARS',
    control='UNKNOWN_NO_ASSUMED_TEAM', challenger='UNIFORM_TWO_CONTEST_POSITION_LAYOUTS',
    prospective_margin_minutes=15, trials_per_arm=1000, maximum_pairs_per_source_run=MAX_TRIAL_PAIRS_PER_RUN,
    primary_metric='trifecta.hit1', minimum_paired_races=MIN_TUNE_RACES, minimum_paired_days=MIN_TUNE_DAYS,
    secondary_metrics=['trifecta.hit4', 'trifecta.log_loss', 'trifecta.brier', 'trifecta.ece_10_equal_width'],
    automatic_promotion=False,
)
STUDY_SHA256 = digest(REGISTRATION)
CONTEST_FIELDS = frozenset(('contest_study_sha256', 'contest_layout_sha256', 'contest_forecast',
                            'contest_forecast_sha256'))


def study_active(day):
    day = checked_day(day).isoformat()
    return REGISTRATION['first_day'] <= day <= REGISTRATION['last_day']


def contest_hypotheses(layout):
    # The official-source projector has validated one two-rider second position.
    slot, = (position for group in layout for position in group if isinstance(position, tuple))
    return [dict(lines=[[occupant if position == slot else position for position in group] for group in layout]
                       + [[solo]], weight=.5)
            for occupant, solo in (slot, slot[::-1])]


def checked_prospective_contest(case, day):
    """Accept a candidate only when its clocks, history and output law match its control."""
    fields = CONTEST_FIELDS & case.keys()
    if not fields:
        return None
    if (fields != CONTEST_FIELDS or not study_active(day) or case['line_status'] != 'CONTESTED'
            or case['contest_study_sha256'] != STUDY_SHA256):
        raise ValueError('GORICAL_LINE_CONTEST_STUDY_BINDING')
    checked_sha(case['contest_layout_sha256'])
    candidate = case['contest_forecast']
    control = case['forecast']
    cutoff, inputs = clock(case['cutoff_at']), clock(case['inputs_as_of'])
    if (cutoff.astimezone(RACE_TIMEZONE).date().isoformat() != day
            or not case['race_id'].startswith(day.replace('-', '')) or inputs > cutoff - T15
            or digest(candidate) != checked_sha(case['contest_forecast_sha256'])
            or clock(candidate['cutoff_at']) != cutoff or clock(candidate['inputs_as_of']) != inputs
            or candidate['race_id'] != case['race_id'] or candidate['training_sha256'] != case['training_sha256']
            or any(candidate[key] != control[key] for key in ('race_id', 'cutoff_at', 'inputs_as_of',
                                                            'seed', 'training_sha256', 'model_version', 'config'))
            or candidate['coverage']['line_source'] != 'supplied_hypotheses'
            or checked_sha(candidate['input_sha256']) == checked_sha(control['input_sha256'])
            or candidate['marginals'].keys() != control['marginals'].keys()):
        raise ValueError('GORICAL_LINE_CONTEST_FORECAST_BINDING')
    cars = sorted(candidate['marginals'])
    trials = candidate['simulation']['line_hypothesis_trials']
    if (len(cars) not in (7, 9) or not set(cars) <= set('123456789')
            or control['simulation']['trials'] != REGISTRATION['trials_per_arm']
            or candidate['simulation']['trials'] != REGISTRATION['trials_per_arm']
            or len(trials) != 2 or any(type(count) is not int or count < 1 for count in trials)
            or sum(trials) != REGISTRATION['trials_per_arm']):
        raise ValueError('GORICAL_LINE_CONTEST_TRIAL_SUPPORT')
    for distribution, size in ((candidate['trifecta'], 3), (candidate['exacta'], 2),
                               (candidate['phases']['GOAL']['leader'], 1)):
        if type(distribution) is not dict or distribution.keys() != {'-'.join(order) for order in permutations(cars, size)}:
            raise ValueError('GORICAL_LINE_CONTEST_FORECAST_SUPPORT')
        race_metrics(distribution, cars[:size])
    return candidate


def verify_official_contest_input(case, race_inputs, layout):
    """Rebuild both forecast input hashes from the runner's own authenticated source read."""
    if not layout or digest(layout) != case['contest_layout_sha256']:
        raise ValueError('GORICAL_LINE_CONTEST_LAYOUT_BINDING')
    baseline, _ = _card(race_inputs)
    contender, _ = _card(dict(race_inputs, line_hypotheses=contest_hypotheses(layout)))
    history_sha = case['training_sha256']
    if (_sha(dict(card=baseline, history_sha256=history_sha)) != case['forecast']['input_sha256']
            or _sha(dict(card=contender, history_sha256=history_sha)) != case['contest_forecast']['input_sha256']):
        raise ValueError('GORICAL_LINE_CONTEST_INPUT_BINDING')


def run_bounded_contest(race_inputs, history, seed):
    """Keep an optional simulation from delaying the runner's control forecast seal."""
    payload = json.dumps(dict(race=race_inputs, history=history, seed=seed), allow_nan=False)
    process = subprocess.run([sys.executable, '-m', __name__], input=payload, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                             timeout=CONTEST_PROCESS_SECONDS)
    return json.loads(process.stdout)


if __name__ == '__main__':
    data = json.load(sys.stdin)
    forecast = predict(data['race'], data['history'], seed=data['seed'], config=SimulationConfig())
    json.dump(forecast, sys.stdout, allow_nan=False)
