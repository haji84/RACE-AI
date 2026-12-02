"""Aggregate matched prospective race scores without disclosing individual races."""

from collections import defaultdict

from research.chatgpt_dt_r1.policy import checked_day, digest

from .replay import _summarize, paired_day_interval


_MARKETS = ('trifecta', 'exacta')


def matched_comparison_study():
    """Return the fixed matched forecast comparison registered on Issue #611."""
    study = dict(
        schema='GORICAL_MATCHED_OFFICIAL_PERIOD_STUDY_V1',
        registered_at='2026-12-02T08:56:08+00:00',
        registration_issue_comment=7340130917,
        first_day='2026-12-03',
        last_day='2026-12-09',
    )
    return dict(study, study_sha256=digest(study))


def _market_summary(by_day):
    paired_log_losses = {}
    gorical_rows, existing_rows = [], []
    for day, pairs in sorted(by_day.items()):
        # Use stable order even when equally eligible races arrive in a
        # different order. Only metric aggregates leave this function.
        ordered = sorted(pairs, key=lambda pair: tuple(tuple(sorted(row.items())) for row in pair))
        gorical_rows.extend(gorical for gorical, _ in ordered)
        existing_rows.extend(existing for _, existing in ordered)
        paired_log_losses[day] = [(gorical['log_loss'], existing['log_loss']) for gorical, existing in ordered]
    gorical, existing = _summarize(gorical_rows), _summarize(existing_rows)
    return {
        'gorical': gorical,
        'existing': existing,
        'paired_days': len(paired_log_losses),
        'gorical_minus_existing_log_loss': gorical['log_loss'] - existing['log_loss'],
        'paired_jst_day_log_loss_ci95': paired_day_interval(paired_log_losses),
    }


def summarize_matched_days(matched_days):
    """Pool paired race metrics per version and market, using JST-day clusters.

    Group-level denominators describe the trifecta cohort when present and
    otherwise the exacta cohort. The market summaries keep their own counts.
    """
    groups = defaultdict(lambda: defaultdict(dict))
    for day, day_groups in matched_days.items():
        checked_day(day)
        for identity, markets in day_groups.items():
            for market, pairs in markets.items():
                if market not in _MARKETS:
                    raise ValueError('GORICAL_MATCHED_MARKET_UNSUPPORTED')
                if pairs:
                    groups[identity][market][day] = pairs

    reports = []
    for (version, arm, model_id, model_sha, model_file_sha), markets in sorted(groups.items()):
        scores = {market: _market_summary(markets[market]) for market in _MARKETS if market in markets}
        cohort = scores.get('trifecta') or scores['exacta']
        reports.append(dict(
            gorical_model_version=version, arm=arm, model_id=model_id,
            model_sha256=model_sha, model_file_sha256=model_file_sha,
            paired_races=cohort['gorical']['races'], paired_days=cohort['paired_days'],
            information_clock_shared=True, previous_results_replayed_for_existing=arm in ('dt_r1', 'gorione'),
            scores=scores,
        ))
    return reports
