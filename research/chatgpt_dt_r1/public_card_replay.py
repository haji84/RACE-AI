"""Run the frozen DT-R1 against a caller-projected, pre-cutoff starter card.

This adapter does no source acquisition, result parsing, history loading, or
attestation. The caller owns provenance and must establish that the source
projection excludes outcomes. Calculation can be after the real cutoff.
"""
from datetime import date
import math
import re
from urllib.parse import urlsplit

from race_ai.keirin_dossier_conditions import GRADES, ROUND_PATTERNS, round_stage
from scripts.keirin_dt_r1_future_shadow import load_frozen

from . import public_shortlists
from .abilities import augment_abilities
from .admission import _lines
from .agari import augment_agari
from .context import augment_features
from .data import _class, input_digest
from .features import FeatureBuilder
from .pipeline import forecast_row
from .policy import check_race_day, checked_cars, checked_sha, clock, digest, validate_forecast


SCOPE = 'RETROSPECTIVE_RESULT_FREE_STARTER_CARD'
_CARD = {'race_id', 'published_cutoff_at', 'observed_at', 'source_url', 'source_sha256',
         'competition', 'round_stage', 'riders'}
_RIDER = {'car', 'registration', 'rider_class', 'points', 'style', 'b_count'}
_CLASSES = ('SS', 'S1', 'S2', 'A1', 'A2', 'A3', 'L1')
_STYLES = {'逃': 'NIGE', '両': 'RYO', '追': 'OI', '捲': 'MAKURI', '差': 'SASHI',
           '自在': 'JIZAI', 'MARK': 'OI', 'ALLROUND': 'RYO'}
_STYLES.update({key: key for key in ('NIGE', 'RYO', 'OI', 'MAKURI', 'SASHI', 'JIZAI', 'UNKNOWN')})
_MISSING = ('win_rate', 'top2_rate', 'top3_rate', 'age', 'gear_ratio')
_SOURCE_HOSTS = {'github.com', 'raw.githubusercontent.com', 'keirin.jp', 'www.keirin.jp',
                 'kdreams.jp', 'www.kdreams.jp', 'keirin.kdreams.jp', 'keirin.netkeiba.com',
                   'www.winticket.jp', 'winticket.jp'}


def _require(ok, reason):
    if not ok:
        raise ValueError('DT_R1_PUBLIC_CARD_REPLAY_' + reason)


def _number(value, low, high):
    if value is None:
        return None
    _require(type(value) in (int, float) and low <= value <= high and math.isfinite(value), 'RIDER_NUMBER')
    return float(value)


def _rider(raw):
    registration = raw.get('registration')
    _require(registration is None or (type(registration) is str and registration != '000000' and
             re.fullmatch(r'[0-9]{6}', registration)), 'REGISTRATION')
    rider_class, style = raw.get('rider_class'), raw.get('style')
    _require(rider_class is None or rider_class in _CLASSES, 'RIDER_CLASS')
    _require(style is None or (type(style) is str and style in _STYLES), 'STYLE')
    points = _number(raw.get('points'), .01, 150)
    return dict(car=raw['car'], official_registration_id=registration,
        identity_key=digest({'namespace': 'KEIRIN_JP_OFFICIAL_REGISTRATION',
                             'registration': registration}) if registration else None,
        identity_status='CALLER_PROJECTED_REGISTRATION' if registration else 'UNRESOLVED_RACE_SCOPED',
        identity_usable=registration is not None, identity_collision=False, identity_collision_risk=registration is None,
        rider_class=rider_class or '', style=_STYLES[style] if style is not None else 'UNKNOWN',
        competition_points=points, b_count=_number(raw.get('b_count'), 0, 200), **dict.fromkeys(_MISSING),
        missing_fields=list(_MISSING) + (['competition_points'] if points is None else []))


def _source_url(url):
    _require(type(url) is str and len(url) <= 512 and re.fullmatch(r'[!-~]+', url), 'SOURCE_URL')
    parsed = urlsplit(url)
    _require(parsed.scheme == 'https' and parsed.netloc in _SOURCE_HOSTS and parsed.path.startswith('/') and
             not parsed.fragment and not re.search(r'(?i)result|payout|settlement|%|\\', parsed.path + parsed.query),
             'SOURCE_URL')
    return url


def _project(card, calculated_at):
    _require(type(card) is dict and _CARD <= card.keys() <= (_CARD | {'line_groups'}), 'CARD_FIELDS')
    rid = card['race_id']
    _require(type(rid) is str and re.fullmatch(r'20[0-9]{8}(?:0[1-9]|1[0-2])', rid), 'RACE_ID')
    day = date.fromisoformat(rid[:8]).isoformat()
    cutoff, observed = card['published_cutoff_at'], card['observed_at']
    check_race_day(day, cutoff)
    _require(clock(observed) < clock(cutoff) and clock(observed) <= clock(calculated_at), 'SOURCE_CLOCK')
    _source_url(card['source_url'])
    checked_sha(card['source_sha256'])
    grade, stage = card['competition'], card['round_stage']
    _require(grade is None or (type(grade) is str and grade in GRADES), 'COMPETITION')
    if stage is not None:
        _require(type(stage) is str and len(stage) <= 80, 'ROUND_STAGE')
        stage = stage if stage in ROUND_PATTERNS else round_stage(stage)
        _require(stage is not None, 'ROUND_STAGE')
    raw_riders = card['riders']
    _require(type(raw_riders) is list and 3 <= len(raw_riders) <= 9 and all(
        type(raw) is dict and 'car' in raw and raw.keys() <= _RIDER for raw in raw_riders), 'RIDER_FIELDS')
    cars = checked_cars([raw['car'] for raw in raw_riders])
    riders = [_rider(raw) for raw in sorted(raw_riders, key=lambda raw: raw['car'])]
    registrations = [r['official_registration_id'] for r in riders if r['official_registration_id'] is not None]
    _require(len(registrations) == len(set(registrations)), 'DUPLICATE_REGISTRATION')
    groups = card.get('line_groups')
    if groups is not None:
        _require(type(groups) is list and all(type(group) is list and group for group in groups), 'LINE_GROUPS')
        if groups:
            _require(set(checked_cars([c for group in groups for c in group], len(cars))) == set(cars), 'LINE_ROSTER')
    race_class = _class(riders)
    row = dict(race_id=rid, day=day, venue_code=rid[8:10], race_class=race_class, race_type=stage,
        meeting_grade=grade, cohort='retrospective', field_size=len(cars), field_supported=True,
        riders=riders, source_sha256=card['source_sha256'], **_lines(card, cars, race_class))
    row['input_sha256'] = input_digest(row)
    return row


class PublicCardReplay:
    """Read the pinned model and geometry once for repeated offline inference."""

    def __init__(self, repo):
        self._model, self._venues = load_frozen(repo)

    def predict(self, card, *, calculated_at):
        """Return private `{forecast, selection, evidence}` without any race outcome."""
        row = _project(card, calculated_at)
        cutoff, observed = card['published_cutoff_at'], card['observed_at']
        meta = self._model.fit_meta
        information_end = max(meta['training_last_day'], meta['temperature_calibration']['end_day'],
                              meta.get('parameter_information_end_day', ''))
        _require(information_end < row['day'] and clock(meta['created_at']) <= min(clock(cutoff), clock(calculated_at)),
                 'MODEL_FROM_FUTURE')
        context_at = min(cutoff, calculated_at, key=clock)
        features = FeatureBuilder().transform(row)
        features = augment_abilities(augment_agari(augment_features([features], venue_store=self._venues,
            as_of=context_at, allow_current_geometry_assumption=False)))[0]
        forecast = validate_forecast(forecast_row(self._model, features))
        forecast['scope'] = SCOPE
        selection = public_shortlists.select(forecast, cutoff_at=cutoff, source_at=observed, selected_at=calculated_at)
        evidence = dict(scope=SCOPE, calculated_at=calculated_at, observed_at=observed,
            published_cutoff_at=cutoff, source_url=card['source_url'], source_sha256=card['source_sha256'],
            line_status=row['line_status'], lines_known=row['lines_known'], history_status='MISSING_HISTORY',
            history_races=0, registered_riders=sum(r['identity_usable'] for r in row['riders']))
        return dict(forecast=forecast, selection=selection, evidence=evidence)
