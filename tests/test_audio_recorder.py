from __future__ import annotations

import types
import unittest
from unittest.mock import Mock, patch

import numpy as np

from audio_recorder import PushToTalkRecorder, StreamingAudioRecorder, list_input_devices


class InputDeviceListTests(unittest.TestCase):
    def test_list_keeps_silent_input_and_excludes_devices_that_cannot_deliver_audio(self):
        devices = [
            {"name": "Sortie", "max_input_channels": 0},
            {"name": "Sans trames", "max_input_channels": 1},
            {"name": "Occupé", "max_input_channels": 1},
            {"name": "Disponible", "max_input_channels": 2},
        ]
        streams = {}

        def open_stream(**options):
            stream = Mock()
            index = options["device"]
            streams[index] = stream
            if index == 2:
                stream.start.side_effect = RuntimeError("device busy")
            elif index == 3:
                audio = np.zeros((160, 1), dtype="float32")
                stream.start.side_effect = lambda: options["callback"](audio, len(audio), None, None)
            return stream

        sd = types.SimpleNamespace(
            query_devices=lambda: devices,
            default=types.SimpleNamespace(device=(1, -1)),
            InputStream=Mock(side_effect=open_stream),
        )
        with patch.dict("sys.modules", {"sounddevice": sd}), patch(
            "audio_recorder.FIRST_AUDIO_FRAME_TIMEOUT_SECONDS", 0
        ):
            self.assertEqual(list_input_devices(sample_rate=48000), [("3 - Disponible", "3")])
            self.assertEqual(set(streams), {1, 2, 3})
            for stream in streams.values():
                stream.close.assert_called_once_with()
            for call in sd.InputStream.call_args_list:
                self.assertEqual(call.kwargs["samplerate"], 48000)
                self.assertEqual(call.kwargs["channels"], 1)

            sd.default.device = (3, -1)
            self.assertEqual(
                list_input_devices(),
                [("Micro par défaut", ""), ("3 - Disponible (défaut)", "3")],
            )

    def test_no_default_placeholder_when_device_enumeration_fails(self):
        sd = types.SimpleNamespace(query_devices=Mock(side_effect=RuntimeError("no devices")))
        with patch.dict("sys.modules", {"sounddevice": sd}):
            self.assertEqual(list_input_devices(), [])


class PushToTalkRecorderTests(unittest.TestCase):
    def make_stream(self, *, audio=None, error=None):
        stream = Mock()

        def create_stream(**kwargs):
            def start():
                if error is not None:
                    raise error
                if audio is not None:
                    kwargs["callback"](audio, len(audio), None, None)
            stream.start.side_effect = start
            return stream

        return stream, types.SimpleNamespace(InputStream=Mock(side_effect=create_stream))

    def test_disconnected_device_is_rejected_even_when_stream_start_succeeds(self):
        stream, sd = self.make_stream()
        recorder = PushToTalkRecorder(device="2")
        with patch.dict("sys.modules", {"sounddevice": sd}), patch.object(
            recorder._first_frame, "wait", return_value=False
        ):
            with self.assertRaisesRegex(RuntimeError, "aucune donnée audio"):
                recorder.start()
        stream.close.assert_called_once_with()
        self.assertIsNone(recorder._stream)
        self.assertEqual(recorder.duration_seconds(), 0.0)

    def test_silence_is_valid_audio_and_selected_device_is_preserved(self):
        audio = np.zeros((160, 1), dtype="float32")
        stream, sd = self.make_stream(audio=audio)
        recorder = PushToTalkRecorder(device="2")
        with patch.dict("sys.modules", {"sounddevice": sd}):
            recorder.start()
            result = recorder.stop()
        np.testing.assert_array_equal(result, audio)
        self.assertEqual(sd.InputStream.call_args.kwargs["device"], 2)
        stream.stop.assert_called_once_with()
        stream.close.assert_called_once_with()

    def test_stream_start_failure_closes_device_and_allows_retry(self):
        stream, sd = self.make_stream(error=RuntimeError("device unavailable"))
        recorder = PushToTalkRecorder()
        with patch.dict("sys.modules", {"sounddevice": sd}):
            with self.assertRaisesRegex(RuntimeError, "device unavailable"):
                recorder.start()
        stream.close.assert_called_once_with()
        self.assertIsNone(recorder._stream)
        audio = np.ones((160, 1), dtype="float32")
        _, healthy_sd = self.make_stream(audio=audio)
        with patch.dict("sys.modules", {"sounddevice": healthy_sd}):
            recorder.start()
            np.testing.assert_array_equal(recorder.stop(), audio)

    def test_successful_recording_does_not_mask_a_later_disconnection(self):
        recorder = PushToTalkRecorder()
        _, healthy_sd = self.make_stream(audio=np.zeros((160, 1), dtype="float32"))
        with patch.dict("sys.modules", {"sounddevice": healthy_sd}):
            recorder.start()
            recorder.stop()
        stream, disconnected_sd = self.make_stream()
        with patch.dict("sys.modules", {"sounddevice": disconnected_sd}):
            recorder.FIRST_FRAME_TIMEOUT_SECONDS = 0
            with self.assertRaisesRegex(RuntimeError, "aucune donnée audio"):
                recorder.start()
        stream.close.assert_called_once_with()


class StreamingAudioRecorderTests(unittest.TestCase):
    def test_missing_first_frame_closes_stream_and_a_new_attempt_keeps_initial_samples(self):
        recorder = StreamingAudioRecorder(device="2", block_seconds=0.05)
        silent_stream = Mock()
        healthy_stream = Mock()
        audio = np.zeros((800, 1), dtype="float32")

        def healthy_input(**options):
            healthy_stream.start.side_effect = lambda: options["callback"](audio, len(audio), None, None)
            return healthy_stream

        input_stream = Mock(return_value=silent_stream)
        sd = types.SimpleNamespace(InputStream=input_stream)
        with patch.dict("sys.modules", {"sounddevice": sd}), patch("audio_recorder.FIRST_AUDIO_FRAME_TIMEOUT_SECONDS", 0):
            with self.assertRaisesRegex(RuntimeError, "aucune donnée audio"):
                recorder.start()
            silent_stream.close.assert_called_once_with()

            input_stream.side_effect = healthy_input
            self.assertGreater(recorder.start(), 0)
            np.testing.assert_array_equal(recorder.read(), audio)
            recorder.stop()
        healthy_stream.close.assert_called_once_with()
        self.assertEqual(input_stream.call_args.kwargs["device"], 2)


if __name__ == "__main__":
    unittest.main()
