from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from segment_manager import SegmentedDictationSession


class FakeTranscriber:
    def __init__(self):
        self.calls = []

    def transcribe_file(self, path, *, segment_index: int):
        self.calls.append((Path(path).name, segment_index))
        return SimpleNamespace(text="texte final")


class SegmentedDictationSessionCompletionTests(unittest.TestCase):
    def test_wait_until_finished_waits_for_queued_transcription(self):
        transcriber = FakeTranscriber()
        results = []
        session = SegmentedDictationSession(
            transcriber=transcriber,
            settings_provider=lambda: {},
            on_transcription=results.append,
        )

        with tempfile.TemporaryDirectory() as tmp:
            audio_path = Path(tmp) / "segment.wav"
            audio_path.write_bytes(b"fake wav")

            session._finished_event.clear()
            session._queue.put((1, audio_path, False, ["checkpoint-1"]))
            session._queue.put(None)

            thread = threading.Thread(target=session._transcribe_loop)
            thread.start()

            self.assertTrue(session.wait_until_finished(2.0))
            thread.join(2.0)

        self.assertEqual(transcriber.calls, [("segment.wav", 1)])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].checkpoint_ids, ["checkpoint-1"])


class SegmentedDictationSessionStartupTests(unittest.TestCase):
    def setUp(self):
        self.opening = threading.Event()
        self.can_open = threading.Event()
        self.closed = threading.Event()

        def open_microphone():
            self.opening.set()
            if not self.can_open.wait(2):
                raise RuntimeError("Microphone fictif bloqué")
            return time.monotonic()

        def read_audio(timeout):
            self.closed.wait(timeout)

        self.recorder = self.enterContext(patch("segment_manager.StreamingAudioRecorder")).return_value
        self.recorder.start.side_effect = open_microphone
        self.recorder.read.side_effect = read_audio
        self.recorder.stop.side_effect = self.closed.set
        self.recorder.drain.return_value = []
        self.on_started = Mock()
        self.session = SegmentedDictationSession(
            transcriber=FakeTranscriber(),
            settings_provider=lambda: {},
            on_recording_started=self.on_started,
        )

    def tearDown(self):
        self.session.stop()
        self.can_open.set()
        self.assertTrue(self.session.wait_until_finished(2))

    def test_recording_is_confirmed_only_after_stream_start(self):
        self.session.start()
        self.assertTrue(self.opening.wait(2))
        self.assertFalse(self.session.is_recording())
        self.on_started.assert_not_called()
        with self.assertRaises(TimeoutError):
            self.session.wait_until_started(0)

        self.can_open.set()
        started_at = self.session.wait_until_started(2)
        self.assertTrue(self.session.is_recording())
        self.session.stop()
        self.assertTrue(self.session.wait_until_finished(2))
        self.on_started.assert_called_once_with(started_at)

    def test_cancelling_during_stream_open_prevents_a_late_recording(self):
        self.session.start()
        self.assertTrue(self.opening.wait(2))
        self.session.stop()
        with self.assertRaisesRegex(RuntimeError, "interrompu"):
            self.session.wait_until_started(0)

        self.can_open.set()
        self.assertTrue(self.session.wait_until_finished(2))
        self.recorder.stop.assert_called_once_with()
        self.on_started.assert_not_called()

    def test_microphone_error_is_reported_without_confirming_recording(self):
        self.recorder.start.side_effect = RuntimeError("Microphone fictif indisponible")
        self.session.start()
        with self.assertRaisesRegex(RuntimeError, "indisponible"):
            self.session.wait_until_started(2)

        self.assertFalse(self.session.is_recording())
        self.assertTrue(self.session.wait_until_finished(2))
        self.recorder.stop.assert_called_once_with()
        self.on_started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
