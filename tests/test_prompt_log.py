import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from aiohttp import web


def load_plugin():
    folder_paths = types.ModuleType("folder_paths")
    folder_paths.get_save_image_path = mock.Mock()
    execution = types.ModuleType("execution")
    execution.PromptExecutor = types.SimpleNamespace(execute_async=mock.AsyncMock())
    server = types.ModuleType("server")
    server.PromptServer = types.SimpleNamespace(instance=types.SimpleNamespace(app=web.Application()))
    spec = importlib.util.spec_from_file_location("save_with_ip_test", Path(__file__).resolve().parents[1] / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"folder_paths": folder_paths, "execution": execution, "server": server}):
        spec.loader.exec_module(plugin)
    return plugin


plugin = load_plugin()


class PromptLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.log_path = Path(temp_dir.name) / "log.log"
        patcher = mock.patch.object(plugin, "_PROMPT_LOG_PATH", str(self.log_path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, path="/prompt", headers=None, remote="198.51.100.9", payload=None):
        request = mock.Mock(spec=web.Request)
        request.path = path
        request.method = "POST"
        request.headers = headers or {}
        request.remote = remote
        raw = json.dumps(payload if payload is not None else {"prompt": {}}).encode()
        request.read = mock.AsyncMock(return_value=raw)
        return request

    def entries(self):
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    async def test_both_endpoints_log_accepted_response_id_and_forwarded_ip(self):
        for index, path in enumerate(("/prompt", "/api/prompt")):
            with self.subTest(path=path):
                request = self.request(path, {"X-Forwarded-For": " 203.0.113.8, 192.0.2.1"}, payload={"prompt_id": "requested-id", "extra_data": {"client_ip": "spoofed"}})
                response = web.json_response({"prompt_id": f"accepted-{index}", "number": index, "node_errors": {}})

                async def handler(received):
                    self.assertIs(received, request)
                    self.assertEqual(json.loads(received._read_bytes)["extra_data"]["client_ip"], "203.0.113.8")
                    self.assertEqual(len(self.entries()) if self.log_path.exists() else 0, index)
                    return response

                self.assertIs(await plugin.save_with_ip(request, handler), response)
                entry = self.entries()[index]
                self.assertEqual(entry["prompt_id"], f"accepted-{index}")
                self.assertEqual(entry["client_ip"], "203.0.113.8")
                self.assertEqual(datetime.fromisoformat(entry["timestamp"]).tzinfo, timezone.utc)
        self.assertEqual(len(self.entries()), 2)

    async def test_remote_fallback_and_existing_ip_normalization(self):
        for remote, expected in (("[2001:db8::1]", "2001_db8__1"), ("::1", "127.0.0.1"), (None, "unknown")):
            with self.subTest(remote=remote):
                response = web.json_response({"prompt_id": expected})
                await plugin.save_with_ip(self.request(remote=remote), mock.AsyncMock(return_value=response))
                self.assertEqual(self.entries()[-1]["client_ip"], expected)

    async def test_rejected_and_malformed_responses_are_not_logged(self):
        responses = [
            web.json_response({"prompt_id": "rejected", "error": "invalid"}, status=400),
            web.json_response({"error": "invalid"}, status=500),
            web.json_response({"error": "invalid"}),
            web.json_response({"prompt_id": ""}),
            web.json_response({"prompt_id": 123}),
            web.json_response(["not-an-object"]),
            web.json_response(None),
            web.Response(body=b"not json"),
            web.Response(body=b"\xff"),
            web.Response(),
            web.StreamResponse(),
        ]
        for response in responses:
            with self.subTest(response=response):
                self.assertIs(await plugin.save_with_ip(self.request(), mock.AsyncMock(return_value=response)), response)
                self.assertFalse(self.log_path.exists())

    async def test_handler_failure_is_not_logged(self):
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            await plugin.save_with_ip(self.request(), mock.AsyncMock(side_effect=RuntimeError("rejected")))
        self.assertFalse(self.log_path.exists())

    async def test_values_are_escaped_into_one_line(self):
        prompt_id = 'task\n"second"\rline'
        client_ip = '203.0.113.8\nforged-entry'
        response = web.json_response({"prompt_id": prompt_id})
        await plugin.save_with_ip(self.request(headers={"X-Forwarded-For": client_ip}), mock.AsyncMock(return_value=response))
        self.assertEqual(len(self.log_path.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.entries()[0]["prompt_id"], prompt_id)
        self.assertEqual(self.entries()[0]["client_ip"], client_ip)

    async def test_log_open_failure_preserves_response(self):
        response = web.json_response({"prompt_id": "accepted"})
        with mock.patch("builtins.open", side_effect=PermissionError("read-only")), self.assertLogs(plugin._log, level="WARNING") as logs:
            actual = await plugin.save_with_ip(self.request(), mock.AsyncMock(return_value=response))
        self.assertIs(actual, response)
        self.assertIn("Could not append task log", logs.output[0])

    async def test_log_write_failure_closes_file_and_preserves_response(self):
        response = web.json_response({"prompt_id": "accepted"})
        file_mock = mock.mock_open()
        file_mock.return_value.write.side_effect = OSError("disk full")
        with mock.patch("builtins.open", file_mock), self.assertLogs(plugin._log, level="WARNING"):
            actual = await plugin.save_with_ip(self.request(), mock.AsyncMock(return_value=response))
        self.assertIs(actual, response)
        file_mock.return_value.__exit__.assert_called_once()

    async def test_unrelated_requests_are_not_logged(self):
        for path, method in (("/queue", "POST"), ("/prompt", "GET")):
            request = self.request(path)
            request.method = method
            response = web.json_response({"prompt_id": "unrelated"})
            self.assertIs(await plugin.save_with_ip(request, mock.AsyncMock(return_value=response)), response)
            request.read.assert_not_awaited()
        self.assertFalse(self.log_path.exists())

    async def test_invalid_request_payloads_are_not_logged(self):
        for raw in (b"invalid", b"[]", b""):
            request = self.request()
            request.read.return_value = raw
            response = web.json_response({"error": "invalid"}, status=400)
            self.assertIs(await plugin.save_with_ip(request, mock.AsyncMock(return_value=response)), response)
        self.assertFalse(self.log_path.exists())


if __name__ == "__main__":
    unittest.main()
