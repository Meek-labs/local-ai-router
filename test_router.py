"""Offline tests; no actual model, remote connector, or credentials used."""
import asyncio
import contextlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import router


class Backend(http.server.BaseHTTPRequestHandler):
    mode = "success"
    received = []
    gate = threading.Event()
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_error(404)
            return
        self.send_json({"data": [{"id": "test-model"}, {"id": "text-embedding-test"}]})

    def send_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.__class__.received.append((self.path, json.loads(body), self.headers.get("Authorization")))
        if self.mode == "malformed":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"not-json")
            return
        if self.mode == "http_error":
            self.send_error(500)
            return
        if self.mode == "hold":
            self.gate.wait(5)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_json({"choices": [{"message": {"content": "example"}, "finish_reason": "stop"}],
                            "usage": {"completion_tokens": 1}})


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lock_path = Path(self.tmp.name) / "inference.lock"
        self.lock = router.SharedInferenceLock(self.lock_path)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        Backend.mode = "success"
        Backend.received = []
        Backend.gate.clear()
        self.patch = patch.multiple(router, PORT=self.server.server_port, model_lock=self.lock, API_TOKEN="synthetic-test-token",
                                    SYNC_TIMEOUT=0.2, BACKGROUND_TIMEOUT=3, LOCK_PATH=self.lock_path, RESULT_TTL=0.15)
        self.patch.start()
        with router.jobs_lock:
            router.jobs.clear()

    def tearDown(self):
        Backend.gate.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.patch.stop()
        self.tmp.cleanup()

    def test_models_and_validation(self):
        self.assertEqual(router.list_models(), ["test-model"])
        for tokens in [0, 16385, True]:
            with self.assertRaises(ValueError):
                router.validate("test-model", "sample", tokens)
        for prompt in ["", " ", "x" * 16001]:
            with self.assertRaises(ValueError):
                router.validate("test-model", prompt, 10)
        with self.assertRaises(ValueError):
            router.validate("unknown", "sample", 10)

    def test_success_and_request_parameters(self):
        result = router.query_model("test-model", "sample", 32)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["response"], "example")
        self.assertEqual(len(Backend.received), 1)
        path, body, auth = Backend.received[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertFalse(body["stream"])
        self.assertEqual(body["max_tokens"], 32)
        self.assertEqual(body["ttl"], router.IDLE_TTL)
        self.assertEqual(auth, "Bearer synthetic-test-token")
        self.assertEqual(self.lock_path.read_bytes(), b"")

    def test_background_busy_and_expiration(self):
        Backend.mode = "hold"
        job = router.start_query("test-model", "sample", 32)
        self.assertEqual(job["status"], "running")
        jid = job["job_id"]
        self.assertEqual(router.check_status(jid, 0)["status"], "running")
        self.assertEqual(router.start_query("test-model", "another", 32)["status"], "busy")
        Backend.gate.set()
        self.assertEqual(router.check_status(jid, 2)["status"], "completed")
        self.assertEqual(router.get_result(jid)["response"], "example")
        self.assertEqual(len(Backend.received), 1)
        time.sleep(0.25)
        self.assertEqual(router.get_result(jid)["status"], "not_found")

    def test_ambiguous_response_latches(self):
        Backend.mode = "malformed"
        self.assertEqual(router.query_model("test-model", "sample", 32)["status"], "failed")
        self.assertTrue(self.lock_path.read_bytes())
        self.assertEqual(router.query_model("test-model", "again", 32)["status"], "recovery_required")
        self.assertEqual(len(Backend.received), 1)

    def test_http_error_latches(self):
        Backend.mode = "http_error"
        self.assertEqual(router.query_model("test-model", "sample", 32)["status"], "failed")
        self.assertTrue(self.lock_path.read_bytes())
        self.assertEqual(len(Backend.received), 1)

    def test_read_timeout_latches(self):
        Backend.mode = "hold"
        result = router.query_model("test-model", "sample", 32)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(self.lock_path.read_bytes())
        self.assertEqual(router.query_model("test-model", "again", 32)["status"], "recovery_required")
        self.assertEqual(len(Backend.received), 1)

    def test_pre_send_refusal_clears(self):
        # Validation happens separately; exercise the inference transport directly.
        self.assertTrue(self.lock.acquire("test-model"))
        self.server.shutdown()
        self.server.server_close()
        try:
            result = router.infer("test-model", "sample", 32, 0.2)
        finally:
            self.lock.release()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.lock_path.read_bytes(), b"")
        self.assertEqual(Backend.received, [])

    def test_second_process_lock_and_stale_marker(self):
        self.assertTrue(self.lock.acquire("test-model"))
        script = "import sys; from pathlib import Path; from router import SharedInferenceLock; print(SharedInferenceLock(Path(sys.argv[1])).acquire('test-model'))"
        output = subprocess.check_output([sys.executable, "-c", script, str(self.lock_path)], text=True)
        self.assertEqual(output.strip(), "False")
        self.lock.mark_uncertain("simulated failure")
        self.lock.release()
        with self.assertRaises(router.RecoveryRequired):
            router.SharedInferenceLock(self.lock_path).acquire("test-model")

    def test_stdio_tool_discovery_and_call(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def exercise():
            env = dict(os.environ, LOCAL_AI_PORT=str(self.server.server_port),
                       LM_API_TOKEN="synthetic-test-token", HOME=self.tmp.name, LOCALAPPDATA=self.tmp.name)
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(router.__file__).resolve())], env=env)
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                        {"list_models", "query_model", "start_query", "check_status", "get_result"})
                    result = await session.call_tool("list_models", {})
                    self.assertFalse(result.isError)
                    self.assertIn("test-model", str(result))
        asyncio.run(exercise())

    def test_recovery_refuses_running_backend(self):
        self.assertTrue(self.lock.acquire("test-model"))
        self.lock.mark_uncertain("simulated")
        self.lock.release()
        with patch("builtins.input", return_value="BACKEND STOPPED"):
            with self.assertRaises(SystemExit):
                router.recover_lock_command()
        self.assertTrue(self.lock_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
