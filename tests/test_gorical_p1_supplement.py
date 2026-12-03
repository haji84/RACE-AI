"""Check the bounded supplement to an independently attested P1 batch."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai.gorical import supplement
from race_ai.gorical.freeze import _slot


DAY = '2026-12-04'
AT = datetime(2026, 12, 4, 1, tzinfo=timezone.utc)
PIN = 'a' * 40
HEAD = 'b' * 40
CODE = 'c' * 40
SOURCE = dict(run_id=43, run_attempt=1, head_sha='d' * 40, day=DAY)
RUN = '42'
PARENT = 'e' * 64


def marker(*slots):
    return dict(schema='GORICAL_P1_SUPPLEMENT_V1', parent_run=RUN, parent_code=CODE,
                parent_slots=[PARENT], source=SOURCE, slots=sorted(slots))


class GoricalP1SupplementTests(unittest.TestCase):
    def test_plan_chooses_at_most_two_unsealed_races_with_readback_time(self):
        ids = ['202612040001', '202612040002', '202612040003', '202612040004', '202612040005']
        originals = {
            race: dict(cutoff_at=(AT + timedelta(minutes=minutes)).isoformat())
            for race, minutes in zip(ids, (20, 22, 23, 24, 25), strict=True)
        }
        store = SimpleNamespace(index={'originals': originals})
        parents = [dict(run_id=RUN, code_sha=CODE, slot_sha256=PARENT)]
        with (patch.object(supplement.official, 'RecordStore', return_value=store) as reader,
              patch.object(supplement, 'frozen_slots', return_value={_slot(DAY, ids[1]), PARENT})):
            self.assertEqual(supplement.plan(Path('.'), PIN, SOURCE, parents, at=AT),
                             marker(_slot(DAY, ids[2]), _slot(DAY, ids[3])))
            reader.assert_called_once_with(Path('.'), DAY, index_commit=PIN)
            self.assertIsNone(supplement.plan(Path('.'), PIN, dict(SOURCE, day='2026-12-03'), parents, at=AT))

    def test_replayed_notice_has_the_same_slots_after_archive_advances(self):
        plan = marker('1' * 64, '2' * 64)
        notice = dict(day=DAY, parent_run=RUN, archive_commit=PIN)
        marked, packet = supplement.marker_path(RUN), supplement.origin_packet_path(RUN)
        with (patch.object(supplement.archive, '_cmd', side_effect=[(0, ''), (0, marked + '\n' + packet)] * 2),
              patch.object(supplement.archive, 'read_blob_bytes', return_value=json.dumps(plan).encode()),
              patch.object(supplement, 'verify_day_records', return_value=[
                  ({}, b'cipher', dict(run_id=RUN, code_sha=CODE, slot_sha256=PARENT)),
              ]) as read):
            left = supplement.authorized_slots(Path('.'), HEAD, day=DAY, notice=notice)
            right = supplement.authorized_slots(Path('.'), '9' * 40, day=DAY, notice=notice)
        self.assertEqual(left, ('1' * 64, '2' * 64))
        self.assertEqual(right, left)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(read.call_args.kwargs['slots'], (PARENT,))

    def test_cannot_authorize_a_descendant_or_replaced_parent_origin(self):
        plan = marker('1' * 64)
        notice = dict(day=DAY, parent_run=RUN, archive_commit=PIN)
        marked, packet = supplement.marker_path(RUN), supplement.origin_packet_path(RUN)
        for command_outputs, parent in (
            ([(1, '')], None),
            ([(0, ''), (0, packet)], None),
            ([(0, ''), (0, marked)], None),
            ([(0, ''), (0, marked + '\n' + packet)], '41'),
        ):
            with (self.subTest(parent=parent), patch.object(supplement.archive, '_cmd', side_effect=command_outputs),
                  patch.object(supplement.archive, 'read_blob_bytes', return_value=json.dumps(plan).encode()),
                  patch.object(supplement, 'verify_day_records', return_value=[
                      ({}, b'cipher', dict(run_id=parent, code_sha=CODE, slot_sha256=PARENT)),
                  ])):
                with self.assertRaisesRegex(ValueError, 'GORICAL_SUPPLEMENT_'):
                    supplement.authorized_slots(Path('.'), HEAD, day=DAY, notice=notice)
