import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

from app import AssistantApp


class FlyDictationHotkeyTests(unittest.TestCase):
    def setUp(self):
        self.app = AssistantApp.__new__(AssistantApp)
        self.app._fly_keyboard = None
        self.app._fly_dictation_hook_handles = []
        self.app._fly_dictation_lock = threading.Lock()
        self.app._fly_dictation_key_down = False
        self.app.fly_dictation_status_var = Mock()
        self.app.log_debug = Mock()
        self.app.root = Mock()
        self.settings = {"enabled": True, "key": "²"}
        self.app.get_fly_dictation_settings = Mock(return_value=self.settings)
        self.keyboard = Mock(KEY_DOWN="down", KEY_UP="up")
        modules = patch.dict(sys.modules, {"keyboard": self.keyboard})
        modules.start()
        self.addCleanup(modules.stop)

    def test_square_binds_only_physical_key_and_ignores_auto_repeat(self):
        self.app.install_fly_dictation_hotkey()
        # On AZERTY keyboard 0.13.5 can map the name "²" to both 41 and 40 (ù/%).
        self.keyboard.hook_key.assert_called_once_with(41, ANY, suppress=True)
        callback = self.keyboard.hook_key.call_args.args[1]
        for event_type in ("down", "down", "up"):
            self.assertFalse(callback(SimpleNamespace(event_type=event_type)))
        self.assertEqual(self.app.root.after.call_args_list, [
            call(0, self.app.start_fly_dictation_recording),
            call(0, self.app.stop_fly_dictation_recording),
        ])
        self.assertFalse(self.app._fly_dictation_key_down)

    def test_reassign_and_disable_release_the_previous_binding(self):
        handles = [object(), object(), object()]
        self.keyboard.hook_key.side_effect = handles
        for key in ("²", "F9", "carré"):
            self.settings["key"] = key
            self.app.install_fly_dictation_hotkey()
        self.settings["enabled"] = False
        self.app.install_fly_dictation_hotkey()
        self.assertEqual(self.keyboard.method_calls, [
            call.hook_key(41, ANY, suppress=True), call.unhook(handles[0]),
            call.hook_key("f9", ANY, suppress=True), call.unhook(handles[1]),
            call.hook_key(41, ANY, suppress=True), call.unhook(handles[2]),
        ])

    def test_registration_failure_does_not_fall_back_to_ambiguous_name(self):
        self.keyboard.hook_key.side_effect = ValueError("unavailable")
        self.app.install_fly_dictation_hotkey()
        self.keyboard.hook_key.assert_called_once_with(41, ANY, suppress=True)
        self.assertFalse(self.app._fly_dictation_hook_handles)
        self.app.fly_dictation_status_var.set.assert_called_once_with("Volée: raccourci non installé")
