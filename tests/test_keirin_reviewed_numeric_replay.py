import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import keirin_reviewed_numeric_replay as replay


class ReviewedNumericReplayTests(unittest.TestCase):
    def setUp(self):
        self.census = [{"race_id": "fictional", "race_date": "2026-11-25",
                        "riders": [{"car": 1, "rider_id": "000001", "name": "fixture-only"}]}]
        self.labels = [{"race_id": "fictional", "race_date": "2026-11-25",
                        "car": 1, "rider_id": "000001", "task": "attack", "scope": "B",
                        "window_level": "clip", "value": "B", "note": "fixture-only",
                        "media_sha256": "a" * 64, "reviewer": "fixture-only"}]

    def test_projection_keeps_numeric_links_and_removes_unneeded_fields(self):
        inputs = replay.project_inputs(self.census, self.labels)
        self.assertEqual(inputs["census"][0]["riders"], [{"car": 1, "rider_id": "000001"}])
        self.assertEqual(inputs["reviewed"][0]["value"], "B")
        self.assertNotIn("media_sha256", inputs["reviewed"][0])
        self.assertNotIn("note", inputs["reviewed"][0])
        self.assertNotIn("reviewer", inputs["reviewed"][0])

    def test_payload_requires_exact_input_and_reference_before_learner_runs(self):
        inputs = replay.project_inputs(self.census, self.labels)
        with patch.object(replay, "PROJECTED_SHA", replay.digest(inputs)):
            payload = replay.make_payload(inputs, media_sha="a" * 64)
            self.assertEqual(replay.validate_payload(payload), inputs)
            payload["inputs"]["reviewed"][0]["car"] = 2
            with self.assertRaisesRegex(ValueError, "HOLD_REVIEWED_NUMERIC_INPUT"):
                replay.validate_payload(payload)
            payload["inputs"]["reviewed"][0]["car"] = 1
            payload["safe_report"]["profile_sha256"] = "b" * 64
            with self.assertRaisesRegex(ValueError, "HOLD_REVIEWED_NUMERIC_REFERENCE"):
                replay.validate_payload(payload)

    def test_dirty_projected_payload_cannot_pass_the_field_allowlist(self):
        inputs = replay.project_inputs(self.census, self.labels)
        with patch.object(replay, "PROJECTED_SHA", replay.digest(inputs)):
            payload = replay.make_payload(inputs, media_sha="a" * 64)
        payload["inputs"]["reviewed"][0]["note"] = "fixture-only"
        modified_sha = replay.digest(payload["inputs"])
        payload["safe_report"]["projected_input_sha256"] = modified_sha
        with patch.object(replay, "PROJECTED_SHA", modified_sha):
            with self.assertRaisesRegex(ValueError, "HOLD_REVIEWED_NUMERIC_INPUT"):
                replay.validate_payload(payload)

    def test_verify_rejects_unpinned_cipher_before_decrypt(self):
        output = io.StringIO()
        with TemporaryDirectory() as folder:
            envelope = Path(folder) / "fixture.sealed.json"
            envelope.write_bytes(b"fixture ciphertext")
            with (patch.object(replay.os, "umask"), patch.object(replay.codec, "decrypt_evidence") as decrypt,
                  contextlib.redirect_stdout(output)):
                status = replay.main(["verify", "--ciphertext", str(envelope), "--cipher-sha256", "a" * 64,
                                      "--engine-root", folder])
            decrypt.assert_not_called()
        self.assertEqual(status, 2)
        self.assertIn("HOLD_REVIEWED_NUMERIC_CIPHER_SHA", output.getvalue())


if __name__ == "__main__":
    unittest.main()
