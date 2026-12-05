"""Compare two-point published-line probabilities on four closed official race days."""

from collections import Counter
from datetime import datetime, timezone
from math import isfinite

from research.chatgpt_dt_r1.policy import checked_day

from .model import MODEL_VERSION, SimulationConfig, predict
from .official import (
    LINE_JOINT_PERIOD_ARCHIVE as ARCHIVE, LINE_JOINT_PERIOD_DAYS as DAYS, OFFICIAL_REPLAY,
    _LINE_JOINT_ARMS, _line_joint_day_projection, run_official_replay,
)
from .replay import JST, day_total_interval


PUBLIC_SCHEMA = 'GORICAL_OFFICIAL_LINE_JOINT_PERIOD_PUBLIC_V1'
REGISTRATION_SHA256 = 'c192baafed9f23f61b31b75ce55260bfaeef97e3786cf9010c3b3e7b14348b7f'
MIN_PAIRED_RACES = 100


def run_line_joint_period(repo, day, *, index_commit, private_pem, now=None):
    """Reuse the original T−15 lineup and official result admission on new days."""
    now = datetime.now(timezone.utc) if now is None else now
    if (day != DAYS[0] or index_commit != ARCHIVE or not private_pem
            or now.tzinfo is None or now.astimezone(JST).date() <= checked_day(DAYS[-1])):
        raise ValueError('GORICAL_LINE_JOINT_PERIOD_FIXED_ARCHIVE')

    per_day, daily_scores, day_totals = {}, {}, {}
    combined = Counter()
    config = SimulationConfig()
    same, factor = _LINE_JOINT_ARMS
    for race_day in DAYS:
        report = run_official_replay(repo=repo, day=race_day, index_commit=index_commit, private_pem=private_pem,
                                     count=96, config=config, predict=predict, compare_line_joint=True,
                                     _line_joint_period=True)
        public = _line_joint_day_projection(report, day=race_day, index_commit=index_commit)
        per_day[race_day] = {key: public[key] for key in ('attempted', 'replayed_inputs', 'counts')}
        combined.update(public['counts'])
        paired = public['counts']['paired_races']
        scores = report['line_joint_comparison']['scores']
        if paired:
            if (scores.keys() != set(_LINE_JOINT_ARMS)
                    or any(score['races'] != paired or not isfinite(score['log_loss']) for score in scores.values())):
                raise ValueError('GORICAL_LINE_JOINT_PERIOD_DAY_PAIRING')
            day_totals[race_day] = (paired * (scores[same]['log_loss'] - scores[factor]['log_loss']), paired)
        elif scores:
            raise ValueError('GORICAL_LINE_JOINT_PERIOD_DAY_PAIRING')
        daily_scores[race_day] = scores

    comparison, interval = 'HELD_PAIRED_COVERAGE', None
    if len(day_totals) == len(DAYS) and combined['paired_races'] >= MIN_PAIRED_RACES:
        interval = day_total_interval(day_totals)
        comparison = 'INCONCLUSIVE'
        if interval[1] < 0:
            comparison = 'SAME_TRIAL_FAVORED'
        elif interval[0] > 0:
            comparison = 'INDEPENDENT_MARGINALS_FAVORED'
    public = dict(schema=PUBLIC_SCHEMA, scope=OFFICIAL_REPLAY, archive_commit=ARCHIVE, day=day, days=list(DAYS),
                  model_version=MODEL_VERSION, trials_per_case=config.trials, per_day=per_day, counts=dict(combined),
                  paired_days=len(day_totals), line_comparison=comparison, registration_sha256=REGISTRATION_SHA256,
                  state='SCORED_RESEARCH_ONLY' if day_totals else 'HELD_NO_AUTHENTICATED_PAIRS',
                  independent_future_races=0, operational_model_changed=False)
    return public, dict(report=public, endpoint='SAME_PUBLISHED_LINE_AT_OFFICIAL_FINAL_BACK_AND_WINNER_V1',
                        daily_scores=daily_scores, same_trial_minus_independent_log_loss_ci95=interval)
