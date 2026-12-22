from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import AssistantApp
from local_server import LocalServer
from patient_safety import evaluate_patient_context
from weda_context_manager import WedaContext, WedaContextManager
from weda_import_manager import WedaImportManager


class ConnectorRecordingTests(unittest.TestCase):
    def make_app(self):
        app = AssistantApp.__new__(AssistantApp)
        app._connector_lock = threading.Lock()
        app.connector_job = None
        app.dictation_run_id = 1
        app.config = {"weda": {"context_capture_delay_seconds": 10}}
        app.session = SimpleNamespace(is_running=lambda: True)
        app.call_ui_sync = lambda action, **kwargs: action()
        app.root = SimpleNamespace(after=Mock(), after_idle=Mock())
        app.context_manager = Mock()
        app.get_connector_settings = Mock(return_value={"enabled": True})
        app.log_debug = Mock()
        app.set_connector_job(
            {"id": "dictation-a", "patient_id": "1001", "status": "recording", "dictation_run_id": 1},
            replace=True,
        )
        return app

    def test_stop_rejects_other_patient_or_dictation_and_retries_only_once(self):
        app = self.make_app()
        app.stop_dictation = Mock(return_value=app.session)

        for payload in (
            {"job_id": "dictation-a", "patient_id": "1002"},
            {"job_id": "old-dictation", "patient_id": "1001"},
            {"job_id": "dictation-a", "patient_id": ""},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(app.connector_stop(payload)["status"], "error")
                self.assertEqual(app.get_connector_job()["status"], "recording")
        app.stop_dictation.assert_not_called()

        with patch("app.threading.Thread") as worker:
            payload = {"job_id": "dictation-a", "patient_id": "1001", "collect_after_stop": True}
            first = app.connector_stop(payload)
            retry = app.connector_stop(payload)
        self.assertEqual(first["id"], "dictation-a")
        self.assertTrue(first["context_request_id"])
        self.assertEqual(retry, first)
        app.stop_dictation.assert_called_once()
        worker.return_value.start.assert_called_once()

    def test_stop_from_another_patient_only_stops_audio_and_holds_the_original_dictation(self):
        app = self.make_app()
        app.stop_dictation = Mock(return_value=app.session)
        app.pending_dictation_session = Mock(return_value=app.session)

        with patch("app.threading.Thread") as worker:
            stale = app.connector_stop({"job_id": "old-dictation", "stop_only": True})
            self.assertEqual(stale["status"], "error")
            app.stop_dictation.assert_not_called()
            paused = app.connector_stop({"job_id": "dictation-a", "patient_id": "1002", "stop_only": True})
            self.assertEqual(paused["status"], "recording_stopped")
            self.assertEqual(paused["patient_id"], "1001")
            wrong_patient = app.connector_stop({"job_id": "dictation-a", "patient_id": "1002"})
            self.assertEqual(wrong_patient["status"], "error")
            worker.assert_not_called()
            resumed = app.connector_stop({
                "job_id": "dictation-a", "patient_id": "1001", "collect_after_stop": True,
            })

        self.assertEqual(resumed["status"], "stopping")
        self.assertEqual(resumed["patient_id"], "1001")
        self.assertTrue(resumed["context_request_id"])
        app.stop_dictation.assert_called_once_with()
        self.assertIs(worker.call_args.kwargs["args"][1], app.session)
        worker.return_value.start.assert_called_once_with()

    def test_stop_cuts_audio_while_patient_binding_is_pending(self):
        app = self.make_app()
        app.set_connector_job({"patient_id": ""})
        app.stop_dictation = Mock(return_value=app.session)
        with patch("app.threading.Thread") as worker:
            response = app.connector_stop({
                "job_id": "dictation-a", "patient_id": "1002", "collect_after_stop": True,
            })
        self.assertEqual(response["status"], "recording_stopped")
        self.assertEqual(response["patient_id"], "")
        app.stop_dictation.assert_called_once_with()
        worker.assert_not_called()

    def test_stop_reuses_only_the_context_collected_for_this_recording(self):
        for context in (
            WedaContext(patient_id="1001", visible_text="Historique fictif", raw={"connector_job_id": "dictation-a"}),
            WedaContext(patient_id="1001", visible_text="Historique précédent", raw={"connector_job_id": "old-dictation"}),
            WedaContext(patient_id="1002", visible_text="Autre dossier fictif", raw={"connector_job_id": "dictation-a"}),
        ):
            with self.subTest(context=context):
                app = self.make_app()
                app.context_manager.get_latest.return_value = context
                app.stop_dictation = Mock(return_value=app.session)
                with patch("app.threading.Thread") as worker:
                    response = app.connector_stop({
                        "job_id": "dictation-a", "patient_id": "1001", "collect_after_stop": True,
                    })
                reuse = context.patient_id == "1001" and context.raw["connector_job_id"] == "dictation-a"
                self.assertEqual(response["context_reused"], reuse)
                self.assertEqual(bool(response["context_request_id"]), not reuse)
                self.assertIs(worker.call_args.kwargs["args"][2], context if reuse else None)

    def test_start_defers_patient_binding_until_context_and_confirms_when_the_microphone_opens(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        app = self.make_app()
        app.context_manager = WedaContextManager(Path(directory) / "context.json")
        app.session = None
        app._fly_recording = False
        session = Mock()
        app.start_dictation = Mock(return_value=session)

        def wait_for_microphone(timeout):
            self.assertGreater(timeout, 0)
            self.assertEqual(app.get_bound_connector_job()["status"], "starting")
            self.assertEqual(app.get_bound_connector_job()["patient_id"], "")
            self.assertIsNone(app.context_manager.get_latest())
            self.assertFalse(evaluate_patient_context(None).allows_import)
            return time.monotonic()

        session.wait_until_started.side_effect = wait_for_microphone
        response = app.connector_start({"patient_id": "1001"})

        app.start_dictation.assert_called_once_with(reset_session=True, recording_source="connector")
        self.assertEqual(response, app.get_bound_connector_job())
        self.assertEqual(response["status"], "recording")
        self.assertGreaterEqual(response["startup_ms"], 0)
        self.assertEqual(response["patient_identity"], "")
        self.assertAlmostEqual(response["context_capture_at"] - response["created_at"], 10, places=1)
        app.root.after_idle.assert_not_called()

        context = app.receive_weda_context({
            "connector_job_id": response["id"], "patient_id": "1002", "patient_identity": "Patient fictif B",
            "visible_text": "Historique fictif du dossier sélectionné à la collecte",
        })
        self.assertEqual(context.patient_id, "1002")
        self.assertEqual(app.get_bound_connector_job()["patient_id"], "1002")
        self.assertEqual(app.get_bound_connector_job()["patient_identity"], "Patient fictif B")
        self.assertTrue(evaluate_patient_context(context).allows_import)

    def test_start_timeout_cancels_the_opening_microphone(self):
        app = self.make_app()
        app.session = None
        app._fly_recording = False
        error = TimeoutError("Le microphone met trop de temps à démarrer.")
        session = Mock(wait_until_started=Mock(side_effect=error))
        app.start_dictation = Mock(return_value=session)

        response = app.connector_start({"patient_id": "1001"})

        session.stop.assert_called_once_with()
        self.assertEqual(response, {"status": "error", "message": str(error)})
        self.assertEqual(app.get_bound_connector_job()["status"], "error")
        app.root.after.assert_called_once_with(0, app.on_session_error, error, app.dictation_run_id)

    def test_late_context_switch_does_not_rebind_generated_result(self):
        app = self.make_app()
        context = WedaContext(patient_id="1001", visible_text="Historique fictif A")
        app.context_manager = Mock()
        app.context_manager.wait_for_connector_context.return_value = context
        app.context_manager.get_latest.return_value = WedaContext(patient_id="1001", visible_text="Contexte plus ancien")
        app.set_connector_job({"context_request_id": "collection-a"}, job_id="dictation-a")
        app.set_patient_lock_mode = Mock()
        app.refresh_sent_message = Mock(side_effect=lambda *, context_snapshot: context_snapshot.to_prompt_text())
        app.build_lmstudio_client = Mock()
        app.adjust_lmstudio_client_for_context = Mock()
        app.apply_abbreviations_to_lmstudio_result = lambda text, _label: text
        app.remember_weda_result_payload = Mock(return_value=SimpleNamespace(text="Note fictive", html="Note fictive"))
        app.import_manager = Mock()
        app.import_manager.prepare_result.return_value = SimpleNamespace(id="request-a")
        app.finalize_connector_primary_result = Mock()

        def response(*args):
            app.context_manager.get_latest.return_value = WedaContext(patient_id="1002", visible_text="Historique fictif B")
            return SimpleNamespace(text="Note fictive", elapsed_seconds=1)

        app.chat_lmstudio_managed_blocking = Mock(side_effect=response)
        app.run_connector_stop_worker(app.get_connector_job(), None)

        app.context_manager.wait_for_connector_context.assert_called_once_with("collection-a", timeout=25)
        app.refresh_sent_message.assert_called_once_with(context_snapshot=context)
        self.assertIn("Historique fictif A", app.chat_lmstudio_managed_blocking.call_args.args[2])
        self.assertEqual(app.import_manager.prepare_result.call_args.kwargs["patient_id"], "1001")
        self.assertIs(app.remember_weda_result_payload.call_args.kwargs["context_snapshot"], context)
        self.assertEqual(app.get_connector_job()["request_id"], "request-a")


class ConnectorTransferHttpTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.contexts = WedaContextManager(Path(directory) / "context.json")
        self.imports = WedaImportManager(Path(directory) / "import.json")
        self.job = {
            "id": "dictation-a", "patient_id": "1001", "status": "waiting_context",
            "context_request_id": "collection-a",
        }
        self.app = AssistantApp.__new__(AssistantApp)
        self.app._connector_lock = threading.Lock()
        self.app.connector_job = self.job
        self.app.dictation_run_id = 1
        self.app.connector_job["dictation_run_id"] = 1
        self.app.context_manager = self.contexts
        self.app.call_ui_sync = lambda action: action()
        server = LocalServer(
            host="127.0.0.1",
            port=0,
            context_manager=self.contexts,
            import_manager=self.imports,
            connector_status_provider=self.app.get_bound_connector_job,
            context_handler=self.app.receive_weda_context,
        )
        server.start()
        self.addCleanup(server.stop)
        self.base = f"http://127.0.0.1:{server._server.server_address[1]}"

    def request(self, path, data=None):
        request = Request(
            self.base + path,
            data=json.dumps(data).encode("utf8") if data is not None else None,
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=3) as response:
            return json.load(response)

    def test_import_requires_exact_result_and_patient(self):
        stale = self.imports.prepare_result("Ancien texte fictif", patient_id="1001")
        expected = self.imports.prepare_result("Note fictive", patient_id="1001", destination="connector_auto")
        path = "/weda/latest-result?"
        self.assertIsNone(self.request(path + f"patient_id=1001&request_id={stale.id}")["request"])
        self.assertIsNone(self.request(path + f"patient_id=1002&request_id={expected.id}")["request"])
        self.assertIsNone(self.request(path + f"request_id={expected.id}")["request"])
        self.assertEqual(self.request(path + f"patient_id=1001&request_id={expected.id}")["request"]["id"], expected.id)

        status = "/weda/import-status"
        self.assertFalse(self.request(status, {
            "request_id": stale.id, "current_patient_id": "1001", "status": "saved",
        })["ok"])
        self.assertFalse(self.request(status, {
            "request_id": expected.id, "current_patient_id": "1002", "status": "saved",
        })["ok"])
        self.assertEqual(self.imports.get_latest().status, "pending")
        self.assertTrue(self.request(status, {
            "request_id": expected.id, "current_patient_id": "1001", "status": "save_unconfirmed",
        })["ok"])
        self.assertEqual(self.imports.get_latest().status, "save_unconfirmed")

    def test_background_context_accepts_only_current_request_and_patient(self):
        context = {
            "patient_id": "1001", "visible_text": "Historique fictif",
            "connector_job_id": "dictation-a", "connector_context_request_id": "collection-a",
        }
        for wrong in (
            {"patient_id": "1002"},
            {"connector_job_id": "previous-dictation"},
            {"connector_context_request_id": "previous-collection"},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(HTTPError) as error:
                self.request("/weda/context", {**context, **wrong})
            self.assertEqual(error.exception.code, 409)
        self.assertIsNone(self.contexts.get_latest())

        self.request("/weda/context", context)
        self.request("/weda/context", {"patient_id": "1001", "visible_text": "Autre lecture du même dossier"})
        snapshot = self.contexts.wait_for_connector_context("collection-a", timeout=0)
        self.assertEqual(snapshot.visible_text, "Historique fictif")
        self.assertIsNone(self.contexts.wait_for_connector_context("wrong", timeout=0))

    def test_first_complete_context_binds_once_and_rejects_another_patient_or_dictation(self):
        self.app.set_connector_job({"patient_id": "", "status": "recording", "context_request_id": ""})
        context = {
            "patient_id": "1002", "visible_text": "Historique fictif B", "connector_job_id": "dictation-a",
        }
        for invalid in (
            {"connector_job_id": "previous-dictation"},
            {"connector_job_id": ""},
            {"patient_id": ""},
            {"visible_text": ""},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(HTTPError) as error:
                self.request("/weda/context", {**context, **invalid})
            self.assertEqual(error.exception.code, 409)
            self.assertEqual(self.app.get_bound_connector_job()["patient_id"], "")
            self.assertIsNone(self.contexts.get_latest())

        self.request("/weda/context", context)
        bound = self.app.get_bound_connector_job()
        self.assertEqual(bound["patient_id"], "1002")
        self.assertTrue(bound["context_captured_at"])
        with self.assertRaises(HTTPError) as error:
            self.request("/weda/context", {**context, "patient_id": "1001"})
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.app.get_bound_connector_job()["patient_id"], "1002")
        self.assertEqual(self.contexts.get_latest().patient_id, "1002")
