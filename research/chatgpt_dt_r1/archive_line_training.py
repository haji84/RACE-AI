"""Reuse DT-R1 lineup validation and ordered ranking for an archive comparison."""
from __future__ import annotations

from hashlib import sha256
import re

from .data import _lines, _race_identity, input_digest
from .features import FEATURE_NAMES
from .model import RankModel, fit_ranker


def attach_archive_lineup(record, line_rows, *, source_sha256):
    """Attach the published order from a pinned archive with the same card roster.

    The caller must bind the pinned lineup source to the card, including a
    complete roster match when combining two archives. A lineup carried in a
    historical database has no attested pre-cutoff clock. Live admission uses
    the official path.
    """
    if record.get('cohort') != 'retrospective' or record.get('pre_cutoff_authenticated'):
        raise ValueError('RETROSPECTIVE_LINEUP_REQUIRED')
    if not isinstance(source_sha256, str) or not re.fullmatch('[a-f0-9]{64}', source_sha256):
        raise ValueError('ARCHIVED_LINE_SOURCE_HASH_REQUIRED')
    rows = list(line_rows)
    identity = record['race_id'], record['day'], record['venue_code']
    if any(_race_identity(row) != identity for row in rows):
        raise ValueError('ARCHIVED_LINE_RACE_MISMATCH')
    updated = dict(record, riders=[dict(rider) for rider in record['riders']],
                   line_archive_sha256=source_sha256, pre_cutoff_authenticated=False)
    updated.update(_lines(rows, updated['riders'], updated['race_class']))
    updated['input_sha256'] = input_digest(updated)
    return updated


def fit_line_arm(rows, *, before, use_lines, max_iter=160):
    """Fit the same core features/labels, masking lineup inputs for the control."""
    if any(tuple(row.get('feature_names', ())) != FEATURE_NAMES for row in rows):
        raise ValueError('CORE_FEATURE_SCHEMA_REQUIRED_FOR_LINE_COMPARISON')
    if use_lines and not any(row.get('lines_known') and row.get('line_archive_sha256') and
                             row.get('top3') and row.get('feature_status') == 'READY' for row in rows):
        raise ValueError('NO_USABLE_ARCHIVED_LINE_LABELS')
    mask = tuple(use_lines or not name.startswith('line_') for name in FEATURE_NAMES)
    return fit_ranker(rows, before=before, ridge=.01, use_pairs=use_lines, max_iter=max_iter,
                      feature_mask=mask)


ARCHIVE_LINE_MODEL_SCHEMA = 'dt-r1-archived-line-research-model-v1'


def _validate_archive_line_model(model):
    from .archive_rider_profile import ARCHIVE_PROFILE_LAYOUT
    from .bundle import _validate_model_parameters
    from .rider_line_context import LINE_CONTEXT_NAMES
    from .rider_line_history import LINE_RELATIONSHIP_NAMES

    relationships = FEATURE_NAMES + LINE_RELATIONSHIP_NAMES
    context = relationships + LINE_CONTEXT_NAMES
    if tuple(model['feature_names']) not in (FEATURE_NAMES, relationships, context, ARCHIVE_PROFILE_LAYOUT):
        raise ValueError('ARCHIVE_LINE_MODEL_FEATURE_SCHEMA_INVALID')
    _validate_model_parameters(model, (*context, *ARCHIVE_PROFILE_LAYOUT))


def seal_archive_line_model(model, owner_public_pem, *, observed_at):
    """Save research parameters with the existing owner-encrypted envelope."""
    from race_ai import keirin_official_run_history as codec
    from .policy import RACE_TIMEZONE, clock

    _validate_archive_line_model(model)
    day = clock(observed_at).astimezone(RACE_TIMEZONE).date().isoformat()
    report = {'day_jst': day, 'scope': ARCHIVE_LINE_MODEL_SCHEMA, 'model_sha256': model['model_sha256']}
    payload = {'day_jst': day, 'schema': ARCHIVE_LINE_MODEL_SCHEMA, 'safe_report': report, 'model': model}
    return codec.seal_evidence(payload, owner_public_pem, day, observed_at)


def open_archive_line_model(cipher, owner_private_pem, *, expected_sha256):
    """Read a pinned research model without touching the live model selection."""
    from race_ai import keirin_official_run_history as codec

    if sha256(cipher).hexdigest() != expected_sha256:
        raise ValueError('LINE_MODEL_ENVELOPE_DIGEST_MISMATCH')
    payload = codec.decrypt_evidence(cipher, owner_private_pem)
    model = payload.get('model')
    if (payload.get('schema') != ARCHIVE_LINE_MODEL_SCHEMA or not isinstance(model, dict) or
            payload['safe_report'].get('scope') != ARCHIVE_LINE_MODEL_SCHEMA or
            payload['safe_report'].get('model_sha256') != model.get('model_sha256')):
        raise ValueError('LINE_MODEL_PAYLOAD_MISMATCH')
    _validate_archive_line_model(model)
    return RankModel.from_dict(model)
