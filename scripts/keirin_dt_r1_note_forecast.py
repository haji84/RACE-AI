"""Retain DT-R1 forecasts before results using the already-verified Site capture."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re

from race_ai import keirin_dt_r1_note_archive as archive
from race_ai import keirin_public_forecasts as public
from race_ai.keirin_note_view import canonical
from research.chatgpt_dt_r1.contest_site_shadow import contest_comparison_from_card
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, starter_input_from_kdreams
from scripts.keirin_capture_public_two_sources import private_dir
from scripts.keirin_publish_secondary_context import _saved_cards


OWNER_PUBLIC_KEY = 'docs/evidence/2026-11-18/keirin_owner_existing_rsa_public_spki3072.pem'


def freeze_note_forecasts(repo, root, note, entry, *, source_note_commit, clock=None, store=None):
    """Use a Site capture already written and read back by the trusted Note cycle.

    The caller supplies the verified archive pointer while the capture is still
    private to that runner. No provider fetch, previous outcome, or final
    result is needed by this forecast path.
    """
    public.need(type(source_note_commit) is str and re.fullmatch('[a-f0-9]{40}',source_note_commit) and
                entry['kind'] == 'research' and len(entry['days']) == 1 and note['dates'] == entry['days'] and
                note['scope'] == 'OWNER_MATCHED_SOURCE_RESEARCH_REFRESH' and
                note['source_profile'] == 'owner-imported-kdreams-netkeirin-20261120' and
                note['formal_model_admission'] is False and note['actual_four_model_forecast_saved'] is False and
                sha256(canonical(note)).hexdigest() == entry['source_content_sha256'], 'DT_R1_NOTE_ADMISSION')
    day, = entry['days']
    clock = clock or (lambda:datetime.now(timezone.utc))
    began = clock()
    public.need(began.utcoffset() is not None and public.when(entry['created_at']) <= began, 'DT_R1_NOTE_CLOCK')
    cards = _saved_cards(private_dir(root),note,entry,day)
    store = store or public.PublicForecastGit(repo)
    saved = archive.saved_ids(store,day=day) if cards else set()
    unseen = [row for row in cards if row[0] not in saved]
    status = dict(state='DT_R1_NOTE_NO_VERIFIED_CARDS',provider_requests=0,eligible_card_races=len(cards),
                  new_forecasts=0,already_retained=len(cards)-len(unseen),held_cards=0)
    if not unseen:
        if cards:
            status['state'] = 'DT_R1_NOTE_ARCHIVE_UNCHANGED'
        return status

    replay = PublicCardReplay(repo)
    records, starter_inputs, comparisons = {}, {}, {}
    for race_id, raw, receipt, cutoff in unseen:
        try:
            starter_input = starter_input_from_kdreams(race_id,raw,receipt,cutoff_hint=cutoff)
            forecast = replay.predict(starter_input['card'],calculated_at=began.isoformat())
        except (ValueError, KeyError, TypeError, OSError):
            status['held_cards'] += 1
            continue
        records[race_id] = dict(forecast,source_note_commit=source_note_commit,
                                source_note_cipher_sha256=entry['cipher_sha256'])
        starter_inputs[race_id] = starter_input
        evidence = forecast['evidence']
        if evidence['line_status'] == 'CONTESTED' and archive.starter_input_timely(day, evidence, began.isoformat()):
            try:
                comparisons[race_id] = contest_comparison_from_card(
                    replay, dict(records[race_id], starter_input=starter_input), raw=raw)
            except (ValueError, KeyError, TypeError, OSError):
                # An unsupported contest has no effect on the ordinary original.
                pass
    if records:
        ended = clock()
        public.need(ended.utcoffset() is not None and began <= ended, 'DT_R1_NOTE_FREEZE_CLOCK')
        for race_id, record in records.items():
            if archive.starter_input_timely(day, record['evidence'], ended.isoformat()):
                record['starter_input'] = starter_inputs[race_id]
                if race_id in comparisons:
                    record['contest_comparison'] = comparisons[race_id]
        saved_now = archive.retain(store,day=day,records=records,
            owner_public_pem=(Path(repo)/OWNER_PUBLIC_KEY).read_bytes(),frozen_at=ended)
        saved_now['already_retained'] += status['already_retained']
        status.update(saved_now)
        if saved_now['new_forecasts'] > 0:
            status['forecasts_frozen_at'] = ended.isoformat()
    return status
