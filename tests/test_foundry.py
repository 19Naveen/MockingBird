"""Foundry uses the existing OpenAI/Anthropic wire formats; no second response adapter is needed."""

import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import _bootstrap  # noqa: F401  (puts src/ on sys.path before the package imports)

from mockingbird import cli
from mockingbird.api import server
from mockingbird.api.providers import bedrock, google
from mockingbird.core import agent, state, store
from mockingbird.ui import dashboard


class FoundryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.settings = patch.multiple(
            state,
            DIR=root,
            CACHE=root / "cache",
            AUTO="fake-foundry",
            REAL=False,
            REPLAY=False,
            REDACT=False,
            NAMESPACE="",
            FAULTS=[],
            QUIET=True,
            JOURNAL=None,
            LEGACY_DESTINATION=None,
            REPLAY_SCOPE="",
        )
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.server = server.serve(0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def post(self, path, body, headers=None):
        request = urllib.request.Request(
            self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.headers.get("Content-Type"), response.read().decode()

    def test_responses_cache_isolates_hosts_prompt_and_backend(self):
        path = "/openai/v1/responses?api-version=2025-01-01"
        body = {"model": "deployment", "input": "extract invoice"}
        headers_a = {"x-mockingbird-upstream": "https://a.openai.azure.com", "api-key": "secret-one"}
        headers_b = {"x-mockingbird-upstream": "https://b.openai.azure.com", "api-key": "secret-two"}

        def text(headers, request=body):
            return json.loads(self.post(path, request, headers)[1])["output"][0]["content"][0]["text"]

        with patch.object(
            agent,
            "run_auto",
            side_effect=[{"text": "a"}, {"text": "b"}, {"text": "changed"}, {"text": "other backend"}],
        ) as auto:
            self.assertEqual(text(headers_a), "a")
            self.assertEqual(text({**headers_a, "api-key": "rotated-secret"}), "a")
            self.assertEqual(text(headers_b), "b")
            self.assertEqual(text(headers_a, {**body, "input": "extract total"}), "changed")
            with patch.object(state, "AUTO", "another-backend"):
                self.assertEqual(text(headers_a), "other backend")
                self.assertEqual(text(headers_a), "other backend")
            self.assertEqual(text(headers_a), "a")
            self.assertEqual(auto.call_count, 4)
        for cache in state.CACHE.glob("*.json"):
            self.assertNotIn("secret", cache.read_text())

    def test_chat_cache_isolates_azure_deployments_and_api_versions(self):
        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        a = "/openai/deployments/a/chat/completions?api-version=1"
        b = "/openai/deployments/b/chat/completions?api-version=1"
        a2 = "/openai/deployments/a/chat/completions?api-version=2"
        headers = {"x-mockingbird-upstream": "https://example.openai.azure.com"}

        def text(path):
            return json.loads(self.post(path, body, headers)[1])["choices"][0]["message"]["content"]

        with patch.object(agent, "run_auto", side_effect=[{"text": "a"}, {"text": "b"}, {"text": "a2"}]):
            self.assertEqual(text(a), "a")
            self.assertEqual(text(a), "a")
            self.assertEqual(text(b), "b")
            self.assertEqual(text(a2), "a2")
            state.REPLAY = True
            self.assertEqual(text(a), "a")
            self.assertEqual(text(b), "b")

    def test_google_native_destination_and_offline_replay_ignore_query_credentials(self):
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        path = "/v1beta/models/gemini:generateContent"
        a = {"x-mockingbird-upstream": "https://generativelanguage.googleapis.com"}
        b = {"x-mockingbird-upstream": "https://us-central1-aiplatform.googleapis.com"}

        def text(route, headers):
            reply = json.loads(self.post(route, body, headers)[1])
            return reply["candidates"][0]["content"]["parts"][0]["text"]

        with patch.object(agent, "run_auto", side_effect=[{"text": "a"}, {"text": "b"}]) as auto:
            self.assertEqual(text(path + "?key=secret-one", a), "a")
            self.assertEqual(text(path + "?key=secret-two", a), "a")
            self.assertEqual(text(path + "?key=secret-two", b), "b")
            self.assertEqual(auto.call_count, 2)
            self.assertNotIn("upstream", json.dumps(auto.call_args.args[1]))
            state.REPLAY = True
            self.assertEqual(text(path + "?key=other-secret", a), "a")
            self.assertEqual(text(path + "?key=other-secret", b), "b")
        for cache in state.CACHE.glob("*.json"):
            self.assertNotIn("secret", cache.read_text())

    def test_old_destinationless_cache_cannot_replay(self):
        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        old_identity = json.dumps(["openai", state.AUTO, state.NAMESPACE, store.req_key(body)])
        old_key = hashlib.sha256(old_identity.encode()).hexdigest()
        state.CACHE.mkdir()
        store.write(state.CACHE / (old_key + ".json"), {"answer": {"text": "old"}})
        state.REPLAY = True
        with (
            patch.object(agent, "run_auto", side_effect=AssertionError("offline")),
            self.assertRaises(urllib.error.HTTPError) as error,
        ):
            self.post("/v1/chat/completions", body)
        self.assertEqual(error.exception.code, 409)
        error.exception.close()

    def test_opt_in_migrates_only_consented_destination_offline(self):
        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        path = "/openai/deployments/a/chat/completions?api-version=2024-06-01"
        destination = {
            "origin": "https://a.openai.azure.com",
            "path": "/openai/deployments/a/chat/completions",
            "api_version": "2024-06-01",
        }
        headers = {"x-mockingbird-upstream": destination["origin"], "api-key": "secret-credential"}
        old_identity = json.dumps(["openai", state.AUTO, state.NAMESPACE, store.req_key(body)])
        old_key = hashlib.sha256(old_identity.encode()).hexdigest()
        state.CACHE.mkdir()
        old_file = state.CACHE / (old_key + ".json")
        old_bytes = b'{"meta":{"api":"openai","backend":"fake-foundry","namespace":""},"answer":{"text":"legacy"}}'
        old_file.write_bytes(old_bytes)
        state.REPLAY = True
        with (
            patch.object(agent, "run_auto", side_effect=AssertionError("must remain offline")),
            patch.object(server, "forward", side_effect=AssertionError("must remain offline")),
        ):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body, headers)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.assertEqual(list(state.CACHE.glob("*.json")), [old_file])
            with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(destination)}):
                cli.configure(["--replay"])
            wrong = {"x-mockingbird-upstream": "https://b.openai.azure.com"}
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body, wrong)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            for other_path in (
                "/openai/deployments/b/chat/completions?api-version=2024-06-01",
                "/openai/deployments/a/chat/completions?api-version=2025-01-01",
            ):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.post(other_path, body, headers)
                self.assertEqual(error.exception.code, 409)
                error.exception.close()
            self.assertEqual(list(state.CACHE.glob("*.json")), [old_file])
            response = json.loads(self.post(path, body, headers)[1])
            self.assertEqual(response["choices"][0]["message"]["content"], "legacy")
            self.assertEqual(old_file.read_bytes(), old_bytes)
            files = set(state.CACHE.glob("*.json"))
            self.assertEqual(len(files), 2)
            new_file = (files - {old_file}).pop()
            self.assertNotIn("secret-credential", new_file.read_text())
            state.LEGACY_DESTINATION = None
            self.assertEqual(
                json.loads(self.post(path, body, headers)[1])["choices"][0]["message"]["content"], "legacy"
            )

    def test_legacy_migration_does_not_replace_concurrent_new_fixture(self):
        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        path = "/v1/chat/completions"
        state.CACHE.mkdir()
        old_key = hashlib.sha256(json.dumps(["openai", state.AUTO, "", store.req_key(body)]).encode()).hexdigest()
        store.write(state.CACHE / (old_key + ".json"), {"meta": {}, "answer": {"text": "legacy"}})
        destination = {"origin": "https://api.openai.com", "path": path, "api_version": ""}
        with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(destination)}):
            cli.configure(["--replay"])

        def concurrent_writer(source, target):
            store.write(Path(target), {"meta": {}, "answer": {"text": "newer"}})
            raise FileExistsError()

        with (
            patch("mockingbird.core.store.os.link", side_effect=concurrent_writer),
            patch.object(agent, "run_auto", side_effect=AssertionError("must remain offline")),
        ):
            reply = json.loads(self.post(path, body)[1])
        self.assertEqual(reply["choices"][0]["message"]["content"], "newer")
        self.assertFalse(list(state.CACHE.glob("*.tmp")))

    def test_google_legacy_migration_accepts_streaming_route_identity(self):
        path = "/v1beta/models/gemini:generateContent"
        streaming_path = "/v1beta/models/gemini:streamGenerateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        request = google.normalize(path, body)
        key = hashlib.sha256(json.dumps(["google", state.AUTO, "", store.req_key(request)]).encode()).hexdigest()
        state.CACHE.mkdir()
        store.write(state.CACHE / (key + ".json"), {"meta": {}, "answer": {"text": "legacy"}})
        destination = {"origin": "https://generativelanguage.googleapis.com", "path": streaming_path, "api_version": ""}
        with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(destination)}):
            cli.configure(["--replay"])
        with patch.object(agent, "run_auto", side_effect=AssertionError("must remain offline")):
            reply = json.loads(self.post(path, body, {"x-mockingbird-upstream": destination["origin"]})[1])
        self.assertEqual(reply["candidates"][0]["content"]["parts"][0]["text"], "legacy")

    def test_google_no_hint_legacy_migration_requires_explicit_unknown_origin(self):
        path = "/v1beta/models/gemini:generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        request = google.normalize(path, body)
        key = hashlib.sha256(json.dumps(["google", state.AUTO, "", store.req_key(request)]).encode()).hexdigest()
        state.CACHE.mkdir()
        old_file = state.CACHE / (key + ".json")
        store.write(old_file, {"meta": {}, "answer": {"text": "legacy"}})
        original = old_file.read_bytes()
        state.REPLAY = True
        with (
            patch.object(agent, "run_auto", side_effect=AssertionError("must remain offline")),
            patch.object(server, "forward", side_effect=AssertionError("must remain offline")),
        ):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.assertEqual(list(state.CACHE.glob("*.json")), [old_file])
            destination = {"origin": None, "path": path, "api_version": ""}
            with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(destination)}):
                cli.configure(["--replay"])
            reply = json.loads(self.post(path, body)[1])
            self.assertEqual(reply["candidates"][0]["content"]["parts"][0]["text"], "legacy")
            self.assertEqual(old_file.read_bytes(), original)
            self.assertEqual(len(list(state.CACHE.glob("*.json"))), 2)
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body, {"x-mockingbird-upstream": "https://generativelanguage.googleapis.com"})
            self.assertEqual(error.exception.code, 409)
            error.exception.close()

    def test_bedrock_no_hint_legacy_migration_requires_explicit_unknown_origin(self):
        path = "/model/test-model/converse"
        body = {"messages": [{"role": "user", "content": [{"text": "hello"}]}]}
        request = bedrock.normalize(path, body)
        key = hashlib.sha256(json.dumps(["bedrock", state.AUTO, "", store.req_key(request)]).encode()).hexdigest()
        state.CACHE.mkdir()
        old_file = state.CACHE / (key + ".json")
        store.write(old_file, {"meta": {}, "answer": {"text": "legacy"}})
        original = old_file.read_bytes()
        state.REPLAY = True
        with (
            patch.object(agent, "run_auto", side_effect=AssertionError("must remain offline")),
            patch.object(server, "forward", side_effect=AssertionError("must remain offline")),
        ):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            destination = {"origin": None, "path": path, "api_version": ""}
            with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(destination)}):
                cli.configure(["--replay"])
            reply = json.loads(self.post(path, body)[1])
            self.assertEqual(reply["output"]["message"]["content"][0]["text"], "legacy")
            self.assertEqual(old_file.read_bytes(), original)
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, body, {"x-mockingbird-upstream": "https://bedrock-runtime.us-east-1.amazonaws.com"})
            self.assertEqual(error.exception.code, 409)
            error.exception.close()

    def test_legacy_migration_rejects_unsafe_config_and_conflicting_metadata(self):
        path = "/v1/chat/completions"
        good = {"origin": "https://api.openai.com", "path": path, "api_version": ""}
        for bad in (
            {**good, "origin": "https://user:secret@api.openai.com"},
            {**good, "origin": False},
            {"path": path, "api_version": ""},
            {**good, "path": path + "?key=secret"},
            {**good, "api_version": "secret?key=bad"},
        ):
            with (
                self.subTest(bad=bad),
                patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(bad)}),
                self.assertRaises(SystemExit),
            ):
                cli.configure(["--replay"])
        with (
            patch.object(state, "REPLAY", False),
            patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(good)}),
            self.assertRaises(SystemExit),
        ):
            cli.configure([])
        with (
            patch.object(state, "REAL", True),
            patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(good)}),
            self.assertRaises(SystemExit),
        ):
            cli.configure(["--replay"])
        with (
            patch.object(state, "REPLAY_SCOPE", "a" * 32),
            patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(good)}),
            self.assertRaises(SystemExit),
        ):
            cli.configure(["--replay"])

        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        state.CACHE.mkdir()
        old_key = hashlib.sha256(json.dumps(["openai", state.AUTO, "", store.req_key(body)]).encode()).hexdigest()
        old_file = state.CACHE / (old_key + ".json")
        store.write(old_file, {"meta": {"api": "anthropic"}, "answer": {"text": "wrong"}})
        with patch.dict(os.environ, {"BRIDGE_MIGRATE_LEGACY_DESTINATION": json.dumps(good)}):
            cli.configure(["--replay"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post(path, body)
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertEqual(list(state.CACHE.glob("*.json")), [old_file])
        old_file.write_text("not-json")
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post(path, body)
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertEqual(list(state.CACHE.glob("*.json")), [old_file])

    def test_journal_key_matches_destination_scoped_cache_file(self):
        state.JOURNAL = dashboard.Journal(Path(self.tmp.name) / "calls.db")
        recorded = threading.Event()
        record = state.JOURNAL.record

        def finish(*args):
            record(*args)
            recorded.set()

        body = {"model": "same", "messages": [{"role": "user", "content": "hello"}]}
        headers = {"x-mockingbird-upstream": "https://a.openai.azure.com"}
        with (
            patch.object(agent, "run_auto", return_value={"text": "saved"}),
            patch.object(state.JOURNAL, "record", side_effect=finish),
        ):
            self.post("/v1/chat/completions", body, headers)
            self.assertTrue(recorded.wait(5))
        call = state.JOURNAL.calls()[0]
        self.assertTrue((state.CACHE / (call.key + ".json")).exists())

    def test_foundry_chat_prefixes_use_existing_openai_response(self):
        body = {"model": "deployed-model", "messages": [{"role": "user", "content": "hello"}]}
        paths = (
            "/models/chat/completions?api-version=2024-05-01-preview",
            "/openai/v1/chat/completions",
            "/openai/deployments/deployed-model/chat/completions?api-version=2024-06-01",
        )
        with patch.object(agent, "run_auto", return_value={"text": "hello"}):
            for path in paths:
                with self.subTest(path=path):
                    content_type, data = self.post(path, body)
                    reply = json.loads(data)
                    self.assertEqual(content_type, "application/json")
                    self.assertEqual(reply["choices"][0]["message"]["content"], "hello")
                    self.assertEqual(reply["model"], "deployed-model")
                    self.assertEqual(reply["usage"]["total_tokens"], 0)

    def test_foundry_chat_streamed_tools_use_openai_events(self):
        body = {
            "model": "deployed-model",
            "stream": True,
            "messages": [],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                    },
                }
            ],
        }
        with patch.object(
            agent, "run_auto", return_value={"tool_calls": [{"name": "lookup", "input": {"city": "Paris"}}]}
        ):
            content_type, data = self.post("/models/chat/completions?api-version=2024-05-01-preview", body)
        self.assertEqual(content_type, "text/event-stream")
        chunks = [
            json.loads(line[6:]) for line in data.splitlines() if line.startswith("data: ") and line != "data: [DONE]"
        ]
        call = chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "lookup")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"city": "Paris"})
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_foundry_anthropic_prefix_preserves_messages_contract(self):
        body = {"model": "claude-deployment", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}
        with patch.object(agent, "run_auto", return_value={"text": "hello"}) as answer:
            _, data = self.post("/anthropic/v1/messages", body)
        reply = json.loads(data)
        self.assertEqual(reply["type"], "message")
        self.assertEqual(reply["content"], [{"type": "text", "text": "hello"}])
        self.assertEqual(answer.call_args.args[0], "anthropic")
        self.assertEqual(answer.call_args.args[1], body)

    def test_project_session_standin_accepts_anthropic_foundry_but_rejects_spoof(self):
        body = {"model": "claude", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}
        good = {"x-mockingbird-upstream": "https://example.services.ai.azure.com"}
        bad = {"x-mockingbird-upstream": "https://example.services.ai.azure.com.evil.example"}
        with (
            patch.object(state, "PROJECT_SESSION", "project"),
            patch.object(agent, "run_auto", return_value={"text": "hello"}),
        ):
            reply = json.loads(self.post("/anthropic/v1/messages", body, good)[1])
            self.assertEqual(reply["content"][0]["text"], "hello")
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post("/anthropic/v1/messages", body, bad)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            with patch.object(state, "REAL", True), patch.object(server, "forward") as forward:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.post("/anthropic/v1/messages", body, good)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
                forward.assert_not_called()

    def test_foundry_unsupported_operations_return_501(self):
        for path in ("/models/embeddings", "/api/projects/demo/agents"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as error:
                self.post(path, {})
            self.assertEqual(error.exception.code, 501)
            error.exception.close()

    def test_foundry_real_upstream_hosts_are_allowed_without_accepting_spoofs(self):
        for host in (
            "example.services.ai.azure.com",
            "deployment.eastus2.models.ai.azure.com",
            "models.inference.ai.azure.com",
        ):
            with self.subTest(host=host):
                endpoint = "https://" + host
                self.assertEqual(server.upstream_for("openai", {"x-mockingbird-upstream": endpoint}), endpoint)
        self.assertIsNone(
            server.upstream_for(
                "openai", {"x-mockingbird-upstream": "https://example.services.ai.azure.com.evil.example"}
            )
        )


if __name__ == "__main__":
    unittest.main()
