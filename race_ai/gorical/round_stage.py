"""Recover the scheduled round label from authenticated official race documents."""

from race_ai import keirin_dossier_conditions as conditions
from race_ai import keirin_official_canary_card as cards
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_sp_receipt as receipt

from .meeting_day import (MeetingDayEvidenceHold, _check_race_documents, _HOLD_STAGES,
                          _SOURCE_ERRORS, _verified_card_arguments)


_ERROR = 'GORICAL_SCHEDULED_ROUND_STAGE_UNVERIFIED'


class RoundStageEvidenceHold(ValueError):
    """A rejection whose stage is safe to include in aggregate diagnostics."""

    def __init__(self, stage):
        if stage not in _HOLD_STAGES | {'ROUND_LABEL'}:
            raise ValueError(_ERROR)
        super().__init__(_ERROR)
        self.stage = stage


def verified_scheduled_race_conditions(payload, meta, producer_packet) -> tuple[str | None, str | None]:
    """Read the scheduled grade and round from the same pre-cutoff official sources."""
    try:
        args, day, rid, cutoff = _verified_card_arguments(payload, meta, producer_packet)
    except MeetingDayEvidenceHold as exc:
        raise RoundStageEvidenceHold(exc.stage) from None

    stage = 'OFFICIAL_LIST_OR_DETAIL'
    try:
        _, _, list_at = _check_race_documents(args, day, rid, cutoff)
        detail_at = records.form._aware(args['detail_observed_at'])
        condition = conditions.condition_for_card(args, now=detail_at)
        if (condition['race_id'] != rid or condition['list_sha256'] != args['list_sha256']
                or records.form._aware(condition['source_at']) != list_at):
            raise ValueError(_ERROR)
        stage = 'ROUND_LABEL'
        raw_label = condition['round_label']
        if raw_label is None:
            # The dossier omits unknown syntax. Still compare the exact race
            # row so an absent or contradictory label cannot become unknown.
            raw_label, = [receipt._norm(row['strSyumokuName']) for row in cards._current_rows(args['list_raw'], day)
                          if receipt._norm(row['strRaceNo']) == str(args['race_number'])]
        saved = payload['snapshot']['round_stage']
        if (not raw_label or len(raw_label) > 80 or type(saved) is not str or receipt._norm(saved) != raw_label
                or condition['round_stage'] != conditions.round_stage(raw_label)):
            raise ValueError(_ERROR)
        return condition['meeting_grade'], condition['round_stage']
    except _SOURCE_ERRORS:
        raise RoundStageEvidenceHold(stage) from None


def verified_scheduled_round_stage(payload, meta, producer_packet) -> str | None:
    """Keep the existing scheduled-round-only entry point."""
    return verified_scheduled_race_conditions(payload, meta, producer_packet)[1]
