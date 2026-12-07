import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from yuri.ai.hermes import HermesClient
from yuri.ai.ollama import OllamaError
from yuri.ai.project_tools import ProjectToolServer, ProjectTools
from yuri.ai.reply import ReplyCancelled, ReplyControl


class ProjectToolTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.path = self.workspace / "sample.txt"
        self.path.write_bytes(b"Before\r\nOther line\r\n")
        self.tools = ProjectTools(self.workspace)
        self.args = {"path": "sample.txt", "before": "Before", "after": "After"}

    def test_edits_are_previewed_and_denied_by_default(self):
        self.tools.control = ReplyControl()
        self.assertIn("declined", self.tools.call("edit_file", self.args))
        self.assertEqual(self.path.read_bytes(), b"Before\r\nOther line\r\n")
        review = mock.Mock(return_value=True)
        activity = mock.Mock()
        self.tools.control = ReplyControl(approve=review, activity=activity)
        self.assertIn("Updated", self.tools.call("edit_file", self.args))
        filename, diff = review.call_args.args
        self.assertEqual(filename, "sample.txt")
        self.assertIn("-Before", diff)
        self.assertIn("+After", diff)
        self.assertEqual(self.path.read_bytes(), b"After\r\nOther line\r\n")
        activity.assert_any_call("Changing sample.txt")
        activity.assert_any_call("Changed sample.txt")

    def test_cancelled_or_stale_edit_cannot_overwrite_a_file(self):
        control = ReplyControl()
        self.tools.control = control

        def cancel(_path, _diff):
            control.cancel()
            return True

        control.approve = cancel
        with self.assertRaises(ReplyCancelled):
            self.tools.call("edit_file", self.args)
        self.assertEqual(self.path.read_bytes(), b"Before\r\nOther line\r\n")

        def concurrent_edit(_path, _diff):
            self.path.write_text("Updated elsewhere", encoding="utf-8")
            return True

        self.tools.control = ReplyControl(approve=concurrent_edit)
        with self.assertRaisesRegex(ValueError, "changed during review"):
            self.tools.call("edit_file", self.args)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "Updated elsewhere")

    def test_scope_excludes_external_paths_links_and_hidden_files(self):
        secret = self.root / "outside.txt"
        secret.write_text("outside data", encoding="utf-8")
        (self.workspace / ".env").write_text("private", encoding="utf-8")
        os.link(secret, self.workspace / "linked.txt")
        self.tools.control = ReplyControl()
        for path in ("../outside.txt", str(secret), "linked.txt", ".env", "sample.txt:alternate"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.tools.call("read_file", {"path": path})
        self.assertEqual(self.tools.call("list_files", {"path": "."}), "sample.txt")

    def test_loopback_requires_a_token_and_only_lists_project_tools(self):
        server = ProjectToolServer(self.tools)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/mcp"
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        with self.assertRaises(HTTPError) as rejected:
            urlopen(Request(url, payload), timeout=2)
        self.assertEqual(rejected.exception.code, 403)
        with urlopen(Request(url, payload, {"Authorization": f"Bearer {server.token}"}), timeout=2) as response:
            tools = json.load(response)["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"list_files", "read_file", "edit_file"})

        activity = mock.Mock()
        self.tools.control = ReplyControl(activity=activity)
        payload = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "read_file", "arguments": {"path": "missing.txt"},
        }}).encode()
        with urlopen(Request(url, payload, {"Authorization": f"Bearer {server.token}"}), timeout=2) as response:
            self.assertTrue(json.load(response)["result"]["isError"])
        self.assertTrue(self.tools.control.project_used.is_set())
        self.assertIn("could not finish", activity.call_args.args[0])


class HermesClientTests(unittest.TestCase):
    messages = [{"role": "system", "content": "Instructions"}, {"role": "user", "content": "A question"}]

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.client = HermesClient("http://127.0.0.1:11434", "local-model", 30, Path(directory), None)

    def test_missing_installation_reports_setup_before_attempting_to_launch(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.client.data_dir)}), mock.patch.object(
            self.client, "_start",
        ) as launch:
            with self.assertRaisesRegex(OllamaError, "Install Hermes Agent for Windows"):
                list(self.client.stream_chat(self.messages))
        launch.assert_not_called()

    def test_gateway_exit_during_startup_reports_the_log_without_submitting_a_run(self):
        process = mock.Mock()
        process.poll.return_value = 1

        def start(_launcher):
            self.client._process = process

        with mock.patch.multiple(self.client, _launcher=mock.DEFAULT, _check_model=mock.DEFAULT), mock.patch.object(
            self.client, "_start", side_effect=start,
        ), mock.patch.object(self.client, "_api") as api:
            with self.assertRaisesRegex(OllamaError, "stopped during startup.*gateway.log"):
                list(self.client.stream_chat(self.messages))
        api.assert_not_called()
        self.assertIsNone(self.client._process)

    def test_gateway_requires_documented_run_status_and_stop_capabilities(self):
        with mock.patch.object(self.client, "_api") as api:
            api.return_value = {"features": {"run_submission": True, "run_status": True}}
            with self.assertRaisesRegex(OllamaError, "cancellation support"):
                self.client._check_runs_api()
            self.assertFalse(self.client._runs_ready)
            api.return_value["features"]["run_stop"] = True
            self.client._check_runs_api()
        self.assertTrue(self.client._runs_ready)

    def test_timeout_requests_stop_and_reports_if_gateway_cannot_be_stopped(self):
        self.client.timeout_seconds = 0
        control = ReplyControl()
        with mock.patch.object(self.client, "_ensure_running"), mock.patch.object(
            self.client, "_api", side_effect=[{"run_id": "run_123"}, OSError()],
        ) as api, mock.patch.object(self.client, "_stop_gateway", return_value=False):
            with self.assertRaisesRegex(OllamaError, "Hermes timed out"):
                list(self.client.stream_chat(self.messages, control))
        self.assertEqual([call.args[0] for call in api.call_args_list], ["/runs", "/runs/run_123/stop"])
        self.assertIn("could not confirm", control.hermes_stop)
        self.assertIsNone(self.client.tools.control)

    def test_cancel_stops_the_server_side_run_and_revokes_project_tools(self):
        client = self.client
        control = ReplyControl()
        requests = []

        def api(path, payload=None, **_kwargs):
            requests.append(path)
            if path == "/runs":
                control.cancel()
                return {"run_id": "run_123"}
            if path.endswith("/stop"):
                return {"status": "stopping"}
            return {"status": "cancelled"}

        with mock.patch.object(client, "_ensure_running"), mock.patch.object(client, "_api", side_effect=api):
            with self.assertRaises(ReplyCancelled):
                list(client.stream_chat(self.messages, control))
        self.assertEqual(requests, ["/runs", "/runs/run_123/stop", "/runs/run_123"])
        self.assertIsNone(client.tools.control)
        self.assertIn("run ended (cancelled)", control.hermes_stop)

    def test_requires_local_model_with_tools_and_context(self):
        client = HermesClient("http://127.0.0.1:11434", "local-model", 30, Path("test"), Path.cwd())
        with mock.patch.object(client, "_json", return_value={"capabilities": ["completion"], "model_info": {}}):
            with self.assertRaisesRegex(OllamaError, "tool support"):
                client._check_model()
        with mock.patch.object(client, "_json", return_value={"remote_host": "https://model.invalid"}):
            with self.assertRaisesRegex(OllamaError, "local model"):
                client._check_model()
        with mock.patch.object(client, "_json", side_effect=OSError()):
            with self.assertRaisesRegex(OllamaError, "Start Ollama"):
                client._check_model()
