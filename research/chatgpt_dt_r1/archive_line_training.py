"""Reuse DT-R1 lineup validation and ordered ranking for an archive comparison."""
from __future__ import annotations

import re

from .data import _lines, _race_identity, input_digest
from .features import FEATURE_NAMES
from .model import fit_ranker


def attach_archive_lineup(record, line_rows, *, source_sha256):
    """Attach the published order from a pinned archive with the same card roster.

    ``line_rows`` must come from the independently pinned card's archive and its
    ``line_predictions`` table. A publication carried in a historical database
    has no attested pre-cutoff clock. Live admission uses the official path.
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
