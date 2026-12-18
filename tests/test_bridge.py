import concurrent.futures
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import _bootstrap  # noqa: F401  (puts src/ on sys.path before the package imports)

from mockingbird import cli
from mockingbird.api import server
from mockingbird.core import agent, answers, state, store
from mockingbird.ui import dashboard

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "skills" / "mockingbird" / "bridge.py"

# A user-level hook may already be installed and loaded by Python's .pth file. Test the checkout's copy, not that one.
_spec = importlib.util.spec_from_file_location(
    "mockingbird_hook_repo", Path(__file__).resolve().parents[1] / "hook" / "mockingbird_hook.py"
)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        settings = dict(
            DIR=self.root,
            CACHE=self.root / "cache",
            AUTO="fake",
            REAL=False,
            REDACT=False,
            REPLAY=False,
            REPLAY_SCOPE="",
            NAMESPACE="",
            FAULTS=[],
            QUIET=True,
            JOURNAL=None,
            PROJECT_SESSION="",
        )
        self.settings = patch.multiple(state, **settings)
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.req = {"model": "test", "messages": [{"role": "user", "content": "private prompt"}]}

    def parallel(self, fn):
        barrier = threading.Barrier(8)

        def run(i):
            barrier.wait(timeout=5)
            return fn(i)

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return list(pool.map(run, range(8)))

    def server(self):
        srv = server.serve(0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_port}"

    def post(self, url, req):
        request = urllib.request.Request(
            url + "/v1/messages", json.dumps(req).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def wait_for_idle(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with state.MODE_LOCK:
                if not state.ACTIVE_REQUESTS:
                    return
            time.sleep(0.001)
        self.fail("server did not finish handling the request")

    def test_parser_handles_prose_fences_and_extra_braces(self):
        for text in (
            'prose {broken} ```json\n{"text":"nested {braces}"}\n``` extra {tail}',
            '{"text":"hello"} and {"extra":true}',
        ):
            with self.subTest(text=text):
                self.assertIn("text", agent.parse_answer(text))

    def test_parser_rejects_invalid_shapes(self):
        for text in (
            "nothing",
            '{"text":42}',
            '{"tool_calls":[null]}',
            '{"tool_calls":"bad"}',
            "{}",
            '{"error":"oops","status":"bad"}',
            '{"raw":[]}',
            '{"text":"hi","stop":{}}',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                agent.parse_answer(text)

    def test_validation_survives_optimized_python(self):
        code = "from mockingbird.core.agent import parse_answer; parse_answer('{\"text\":42}')"
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
        out = subprocess.run([sys.executable, "-O", "-c", code], capture_output=True, env=env)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(b"ValueError", out.stderr)

    def test_concurrent_misses_generate_once(self):
        def generate(*_):
            time.sleep(0.1)
            return {"text": "same answer"}

        with patch.object(agent, "run_auto", side_effect=generate) as auto:
            replies = self.parallel(lambda i: answers.get_answer("anthropic", "/v1/messages", self.req, str(i), None))
        self.assertEqual(auto.call_count, 1)
        self.assertEqual([s for _, s in replies].count("FRESH"), 1)
        self.assertTrue(all(a == {"text": "same answer"} for a, _ in replies))
        self.assertEqual(len(list(state.CACHE.glob("*.json"))), 1)

    def test_health_cache_scope_changes_only_on_successful_mode_switch(self):
        url = self.server()

        def scope():
            with urllib.request.urlopen(url + "/health", timeout=5) as response:
                return json.load(response)["cache_scope"]

        with (
            patch.object(state, "REAL", True),
            patch.object(state, "AUTO", ""),
            patch.object(agent, "installed_agents", return_value=[("codex", "codex", "Codex")]),
        ):
            initial = scope()
            replay_scope = state.REPLAY_SCOPE
            self.assertTrue(initial)
            self.assertEqual(scope(), initial)
            with patch.object(state, "ACTIVE_REQUESTS", 1):
                cli.rotate_mode({})
            self.assertEqual(scope(), initial)
            self.assertEqual(state.REPLAY_SCOPE, replay_scope)
            with patch.object(state, "REPLAY", True):
                cli.rotate_mode({})
            self.assertEqual(scope(), initial)
            self.assertEqual(state.REPLAY_SCOPE, replay_scope)
            cli.rotate_mode({})
            second = scope()
            self.assertNotEqual(second, initial)
            self.assertEqual(scope(), second)
            cli.rotate_mode({})
            self.assertNotIn(scope(), (initial, second))

    def test_health_cache_scope_is_unique_to_process(self):
        url = self.server()
        with urllib.request.urlopen(url + "/health", timeout=5) as response:
            current = json.load(response)["cache_scope"]
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        code = "from mockingbird.core import state; print(state.CACHE_SCOPE)"
        other = subprocess.check_output([sys.executable, "-c", code], env=env, text=True).strip()
        self.assertNotEqual(current, other)

    def test_health_cache_scope_does_not_change_when_no_other_mode_exists(self):
        url = self.server()
        with urllib.request.urlopen(url + "/health", timeout=5) as response:
            before = json.load(response)["cache_scope"]
        with (
            patch.object(state, "REAL", True),
            patch.object(state, "AUTO", ""),
            patch.object(agent, "installed_agents", return_value=[]),
        ):
            replay_scope = state.REPLAY_SCOPE
            cli.rotate_mode({})
            self.assertEqual(state.REPLAY_SCOPE, replay_scope)
        with urllib.request.urlopen(url + "/health", timeout=5) as response:
            self.assertEqual(json.load(response)["cache_scope"], before)

    def test_dashboard_delete_changes_health_scope_and_only_deleted_request_is_fresh(self):
        state.REPLAY_SCOPE = "a" * 32
        url = self.server()
        other = {**self.req, "messages": [{"role": "user", "content": "other"}]}
        with patch.object(agent, "run_auto", side_effect=[{"text": "old"}, {"text": "other"}, {"text": "new"}]) as auto:
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "old")
            self.assertEqual(self.post(url, other)["content"][0]["text"], "other")
            self.wait_for_idle()
            with urllib.request.urlopen(url + "/health", timeout=5) as response:
                before = json.load(response)
            entries = dashboard.cache_entries(state.CACHE, [])
            entry = next(e for e in entries if e.asked == "private prompt")
            board = SimpleNamespace(
                snapshot=SimpleNamespace(entries=[entry]),
                stop=SimpleNamespace(set=lambda: None),
                refresh=lambda: None,
                run=lambda: None,
            )

            class Keys:
                keys = iter((ord("x"), ord("x"), ord("q")))

                def nodelay(self, _):
                    pass

                def keypad(self, _):
                    pass

                def getch(self):
                    return next(self.keys)

            with (
                patch.object(dashboard, "Board", return_value=board),
                patch.object(dashboard.threading, "Thread"),
                patch.object(dashboard.curses, "wrapper", side_effect=lambda f: f(Keys())),
                patch.object(dashboard.curses, "curs_set"),
                patch.object(dashboard.curses, "mousemask"),
                patch.object(dashboard.curses, "napms"),
                patch.object(dashboard, "_colours"),
                patch.object(dashboard, "draw"),
            ):
                dashboard.run(
                    None,
                    {},
                    page=2,
                    cache_dir=state.CACHE,
                    delete_entry=lambda key: cli.delete_cached_answer(state.CACHE, key),
                )
            with urllib.request.urlopen(url + "/health", timeout=5) as response:
                after = json.load(response)
            self.assertNotEqual(before["cache_scope"], after["cache_scope"])
            self.assertEqual(before["replay_scope"], after["replay_scope"])
            self.assertEqual(self.post(url, other)["content"][0]["text"], "other")
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "new")
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "new")
            self.assertEqual(auto.call_count, 3)

    def test_dashboard_delete_does_not_change_scope_on_missing_or_failed_file(self):
        state.REPLAY_SCOPE = "a" * 32
        initial = (state.CACHE_SCOPE, state.REPLAY_SCOPE)
        self.assertFalse(cli.delete_cached_answer(self.root, "a" * 64))
        self.assertEqual((state.CACHE_SCOPE, state.REPLAY_SCOPE), initial)
        with patch.object(Path, "unlink", side_effect=PermissionError), self.assertRaises(PermissionError):
            cli.delete_cached_answer(self.root, "a" * 64)
        self.assertEqual((state.CACHE_SCOPE, state.REPLAY_SCOPE), initial)

    def test_switching_back_generates_fresh_once_and_switched_scope_replays_offline(self):
        state.AUTO = agent.auto_cmd("codex")
        options = [("codex", "codex", "Codex"), ("claude", "sonnet", "Claude")]
        url = self.server()

        def health():
            with urllib.request.urlopen(url + "/health", timeout=5) as response:
                return json.load(response)

        def text():
            response = self.post(url, self.req)["content"][0]["text"]
            self.wait_for_idle()
            return response

        with (
            patch.object(agent, "installed_agents", return_value=options),
            patch.object(agent, "run_auto", side_effect=[{"text": "A1"}, {"text": "B"}, {"text": "A2"}]) as auto,
        ):
            self.assertEqual(text(), "A1")
            self.assertEqual(text(), "A1")
            original = {path: path.read_bytes() for path in state.CACHE.glob("*.json")}
            cli.rotate_mode({})
            scope_b = health().get("replay_scope")
            self.assertEqual(text(), "B")
            self.assertEqual(text(), "B")
            cli.rotate_mode({})
            cli.rotate_mode({})
            scope_a2 = health().get("replay_scope")
            self.assertEqual(text(), "A2")
            self.assertEqual(text(), "A2")
            self.assertTrue(scope_b)
            self.assertTrue(scope_a2)
            self.assertNotEqual(scope_b, scope_a2)
            self.assertEqual(auto.call_count, 3)
            recorded_files = set(state.CACHE.glob("*.json"))
            self.assertEqual(len(recorded_files), 3)
            with (
                patch.object(state, "REPLAY", True),
                patch.object(state, "REPLAY_SCOPE", scope_b),
                patch.object(state, "AUTO", agent.auto_cmd("sonnet")),
            ):
                self.assertEqual(text(), "B")
            with patch.object(state, "REPLAY", True), patch.object(state, "REPLAY_SCOPE", scope_a2):
                self.assertEqual(text(), "A2")
            self.assertEqual(set(state.CACHE.glob("*.json")), recorded_files)
            self.assertEqual({path: path.read_bytes() for path in original}, original)
            saved_scopes = {json.loads(path.read_text())["meta"].get("replay_scope") for path in recorded_files}
            self.assertEqual(saved_scopes, {None, scope_b, scope_a2})

        env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
        env.update(
            PYTHONPATH=str(ROOT / "src"),
            BRIDGE_CACHE=str(state.CACHE),
            BRIDGE_DIR=str(self.root / "child-queue"),
            BRIDGE_REPLAY_SCOPE=scope_b,
        )
        code = f"""
import json, threading, urllib.request
from mockingbird import cli
from mockingbird.api import server
from mockingbird.core import state
state.QUIET = True
cli.configure(["--replay", "--model", "sonnet"])
srv = server.serve(0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
req = urllib.request.Request("http://127.0.0.1:%d/v1/messages" % srv.server_port,
                             json.dumps({self.req!r}).encode(), {{"Content-Type":"application/json"}})
with urllib.request.urlopen(req, timeout=5) as response:
    print(json.load(response)["content"][0]["text"])
srv.shutdown()
srv.server_close()
"""
        replay = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(replay.stdout.strip(), "B")

    def test_real_switch_gets_fresh_entry_and_switched_scope_replays_offline(self):
        state.REAL, state.AUTO = True, ""
        options = [("codex", "codex", "Codex")]
        url = self.server()

        def text():
            response = self.post(url, self.req)["content"][0]["text"]
            self.wait_for_idle()
            return response

        replies = [
            (200, "application/json", b'{"content":[{"type":"text","text":"real-one"}]}'),
            (200, "application/json", b'{"content":[{"type":"text","text":"real-two"}]}'),
        ]
        with (
            patch.object(agent, "installed_agents", return_value=options),
            patch.object(server, "forward", side_effect=replies) as forward,
        ):
            self.assertEqual(text(), "real-one")
            self.assertEqual(text(), "real-one")
            cli.rotate_mode({})
            cli.rotate_mode({})
            self.assertEqual(text(), "real-two")
            self.assertEqual(text(), "real-two")
            self.assertEqual(forward.call_count, 2)
            self.assertTrue(state.REPLAY_SCOPE)
            scope = state.REPLAY_SCOPE
            state.REPLAY = True
            self.assertEqual(text(), "real-two")
            self.assertEqual(forward.call_count, 2)
            self.assertEqual(scope, state.REPLAY_SCOPE)

    def test_startup_scope_replays_preexisting_standin_and_real_fixtures(self):
        destination = (("https", "api.anthropic.com", None, ""), "/v1/messages", "")
        req_json = json.dumps(self.req, sort_keys=True)
        standin_identity = json.dumps(["anthropic", "fake", "", destination, req_json])
        standin_key = hashlib.sha256(standin_identity.encode()).hexdigest()
        salt = "|live|https://api.anthropic.com|/v1/messages||stream=False"
        real_key = hashlib.sha256((req_json + salt).encode()).hexdigest()
        state.CACHE.mkdir()
        standin_file = state.CACHE / (standin_key + ".json")
        real_file = state.CACHE / (real_key + ".json")
        standin_data = '{"meta":{},"answer":{"text":"standin fixture"}}'
        real_data = '{"http":{"status":200,"content_type":"application/json","body":"{\\"content\\":[{\\"text\\":\\"real fixture\\"}]}"}}'
        standin_file.write_text(standin_data)
        real_file.write_text(real_data)
        state.REPLAY = True
        url = self.server()
        with (
            patch.object(agent, "run_auto", side_effect=AssertionError("offline")),
            patch.object(server, "forward", side_effect=AssertionError("offline")),
        ):
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "standin fixture")
            state.REAL = True
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "real fixture")
        self.assertEqual(standin_file.read_text(), standin_data)
        self.assertEqual(real_file.read_text(), real_data)

    def test_replay_scope_config_rejects_credentials_or_invalid_values(self):
        for value in ("api-key-secret", "A" * 32, "0" * 31, "0" * 33):
            with self.subTest(value=value), patch.object(state, "REPLAY_SCOPE", value), self.assertRaises(SystemExit):
                cli.configure(["--replay"])

    def test_failed_generation_is_not_cached(self):
        with patch.object(agent, "run_auto", return_value={"error": "failed"}) as auto:
            for i in range(2):
                answers.get_answer("anthropic", "/v1/messages", self.req, str(i), None)
        self.assertEqual(auto.call_count, 2)
        self.assertFalse(state.CACHE.exists())

    def test_redact_bypasses_existing_cache_and_writes_nothing(self):
        state.CACHE.mkdir()
        store.write(store.cache_file(self.req, "anthropic"), {"text": "old private answer"})
        before = list(state.CACHE.iterdir())
        with patch.object(state, "REDACT", True), patch.object(agent, "run_auto", return_value={"text": "new"}) as auto:
            self.assertIsNone(store.cache_file(self.req))
            for i in range(2):
                self.assertEqual(
                    answers.get_answer("anthropic", "/v1/messages", self.req, str(i), None)[0], {"text": "new"}
                )
        self.assertEqual(auto.call_count, 2)
        self.assertEqual(list(state.CACHE.iterdir()), before)

    def test_cache_files_are_private_and_writes_are_atomic(self):
        path = self.root / "entry.json"
        self.parallel(lambda i: store.write(path, {"text": str(i)}))
        self.assertIn("text", json.loads(path.read_text()))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_real_concurrent_misses_forward_once(self):
        state.REAL = True
        url = self.server()

        def forward(*_):
            time.sleep(0.1)
            return 200, "application/json", b'{"content":[{"type":"text","text":"real"}]}'

        with patch.object(server, "forward", side_effect=forward) as upstream:
            replies = self.parallel(lambda _: self.post(url, self.req))
        self.assertEqual(upstream.call_count, 1)
        self.assertTrue(all(r == replies[0] for r in replies))

    def test_live_history_keeps_actual_backend_when_cache_is_disabled(self):
        state.CACHE = None
        state.AUTO = agent.auto_cmd("sonnet")
        state.JOURNAL = dashboard.Journal(self.root / "calls.db")
        url = self.server()
        recorded = threading.Event()
        record = state.JOURNAL.record

        def finish(*args):
            record(*args)
            recorded.set()

        with (
            patch.object(state.JOURNAL, "record", side_effect=finish),
            patch.object(agent, "run_auto", return_value={"text": "synthetic"}),
        ):
            self.post(url, self.req)
            self.assertTrue(recorded.wait(timeout=5))
        call = state.JOURNAL.calls()[0]
        self.assertEqual((call.model, call.source, call.answered_by), ("test", "FRESH", "Claude Code (Sonnet)"))

    def test_real_redact_keeps_no_content_in_cache_journal_or_log(self):
        state.REAL, state.REDACT = True, True
        state.JOURNAL = dashboard.Journal(self.root / "calls.db")
        url = self.server()
        output = io.StringIO()
        recorded = threading.Event()
        record = state.JOURNAL.record

        def finish(*args):
            record(*args)
            recorded.set()

        with (
            patch.object(state, "QUIET", False),
            patch("sys.stderr", output),
            patch.object(server, "forward", return_value=(200, "application/json", b'{"text":"private answer"}')),
            patch.object(state.JOURNAL, "record", side_effect=finish),
        ):
            self.post(url, self.req)
            self.assertTrue(recorded.wait(timeout=5))  # history is recorded after sending the response
        self.assertFalse(state.CACHE.exists())
        self.assertNotIn("private", output.getvalue())
        calls = state.JOURNAL.calls()
        self.assertEqual(calls[0].label, "[redacted]")
        self.assertEqual(calls[0].model, "[redacted]")
        self.assertEqual(calls[0].key, "")

    def test_hook_requires_opt_in_at_import(self):
        code = "import sys; before = list(sys.meta_path); import mockingbird_hook; assert sys.meta_path == before"
        env = {k: v for k, v in os.environ.items() if k != "MOCKINGBIRD_ENABLED"}
        subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT / "hook", check=True)

    def test_hook_requires_opt_in_for_each_redirect(self):
        class URL:
            host, scheme, port = "api.openai.com", "https", None

            def copy_with(self, **kwargs):
                return type("URL", (), kwargs)()

        req = type("Request", (), {"url": URL(), "headers": {}})()
        with patch.object(hook, "bridge_port", return_value=8787), patch.dict(os.environ, {}, clear=True):
            hook._redirect(req)
            self.assertEqual(req.url.host, "api.openai.com")
            os.environ["MOCKINGBIRD_ENABLED"] = "1"
            hook._redirect(req)
            self.assertEqual(req.url.host, "127.0.0.1")

    def test_child_cli_cannot_inherit_hook_opt_in(self):
        with (
            patch.dict(os.environ, MOCKINGBIRD_ENABLED="1", OPENAI_BASE_URL="http://127.0.0.1:8787/v1"),
            patch.object(state, "BRIDGE_PORTS", {8787}),
        ):
            child = agent._child_env()
        self.assertNotIn("MOCKINGBIRD_ENABLED", child)
        self.assertNotIn("OPENAI_BASE_URL", child)

    def test_child_cli_preserves_unrelated_local_provider_proxy(self):
        with (
            patch.dict(os.environ, ANTHROPIC_BASE_URL="http://localhost:20128"),
            patch.object(state, "BRIDGE_PORTS", {8787}),
        ):
            self.assertEqual(agent._child_env()["ANTHROPIC_BASE_URL"], "http://localhost:20128")

    def test_global_hook_upgrade_is_guarded_idempotent_and_reversible(self):
        rc = self.root / ".bashrc"
        original = "# existing shell\n"
        rc.write_text(original + '\n# >>> mockingbird >>>\nexport PYTHONPATH="old"\n# <<< mockingbird <<<\n')
        with patch.object(Path, "home", return_value=self.root), patch.object(cli, "HOOK_DIR", self.root / "hook"):
            cli.hook_global("install")
            cli.hook_global("install")
            self.assertEqual(rc.read_text().count("# >>> mockingbird >>>"), 1)
            self.assertIn('"${MOCKINGBIRD_ENABLED:-}" = 1', rc.read_text())
            cli.hook_global("uninstall")
        self.assertEqual(rc.read_text(), original)

    def _offer_hook(self, cwd, answer=None, *, interactive=True, side_effect=None):
        """Run offer_project_hook with hook installers and input mocked; return (result, hook, hook_global, ask, out)."""
        out = io.StringIO()
        with (
            patch.object(cli, "HOOK_DIR", self.root / "hook"),
            patch.object(cli, "hook") as hook_install,
            patch.object(cli, "hook_global") as global_install,
            patch.dict(os.environ, {"VIRTUAL_ENV": ""}),
            patch("builtins.input", side_effect=side_effect, return_value=answer) as ask,
            contextlib.redirect_stdout(out),
        ):
            result = cli.offer_project_hook(cwd, interactive=interactive)
        return result, hook_install, global_install, ask, out.getvalue()

    def test_offer_hook_noninteractive_never_prompts(self):
        result, hook_install, global_install, ask, _out = self._offer_hook(self.root, interactive=False)
        self.assertFalse(result)
        ask.assert_not_called()
        hook_install.assert_not_called()
        global_install.assert_not_called()

    def test_offer_hook_covered_by_venv_pth_never_prompts(self):
        site = self.root / ".venv" / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        (site / "mockingbird_hook.pth").write_text("import mockingbird_hook\n")
        result, hook_install, global_install, ask, _out = self._offer_hook(self.root, answer="y")
        self.assertFalse(result)
        ask.assert_not_called()
        hook_install.assert_not_called()
        global_install.assert_not_called()

    def test_offer_hook_covered_by_mockingbird_json_never_prompts(self):
        (self.root / ".mockingbird.json").write_text(json.dumps({"auto_route": "azure-openai"}))
        result, hook_install, global_install, ask, _out = self._offer_hook(self.root, answer="y")
        self.assertFalse(result)
        ask.assert_not_called()
        hook_install.assert_not_called()
        global_install.assert_not_called()

    def test_offer_hook_declined_installs_nothing(self):
        result, hook_install, global_install, ask, out = self._offer_hook(self.root, answer="n")
        self.assertFalse(result)
        ask.assert_called_once()
        hook_install.assert_not_called()
        global_install.assert_not_called()
        self.assertIn("without a hook", out)

    def test_offer_hook_installs_into_project_venv_on_yes(self):
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        result, hook_install, global_install, _ask, out = self._offer_hook(self.root, answer="y")
        self.assertTrue(result)
        hook_install.assert_called_once_with("install", str(python))
        global_install.assert_not_called()
        self.assertIn(f"MOCKINGBIRD_ENABLED=1 {python} -m pytest", out)

    def test_offer_hook_installs_globally_on_yes_without_venv(self):
        result, hook_install, global_install, _ask, out = self._offer_hook(self.root, answer="yes")
        self.assertTrue(result)
        global_install.assert_called_once_with("install")
        hook_install.assert_not_called()
        self.assertIn("new terminal", out)

    def test_offer_hook_eof_continues_without_hook(self):
        result, hook_install, global_install, _ask, out = self._offer_hook(self.root, side_effect=EOFError)
        self.assertFalse(result)
        hook_install.assert_not_called()
        global_install.assert_not_called()
        self.assertIn("without a hook", out)

    def _install_hook(self, args, *, via_main=False):
        """Run install_hook (or main) from self.root with hook installers mocked; return (hook, hook_global, out)."""
        out = io.StringIO()
        cwd = Path.cwd()
        try:
            os.chdir(self.root)
            with (
                patch.object(cli, "hook") as hook_install,
                patch.object(cli, "hook_global") as global_install,
                patch.dict(os.environ, {"VIRTUAL_ENV": ""}),
                contextlib.redirect_stdout(out),
            ):
                if via_main:
                    cli.main(args)
                else:
                    cli.install_hook(args)
        finally:
            os.chdir(cwd)
        return hook_install, global_install, out.getvalue()

    def test_install_with_explicit_python_calls_hook(self):
        hook_install, global_install, _out = self._install_hook(["/some/.venv/bin/python"])
        hook_install.assert_called_once_with("install", "/some/.venv/bin/python")
        global_install.assert_not_called()

    def test_install_with_project_venv_python(self):
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        hook_install, global_install, out = self._install_hook([])
        hook_install.assert_called_once_with("install", str(python))
        global_install.assert_not_called()
        self.assertIn(f"Installing the mockingbird hook in {python}", out)
        self.assertIn(f"Run tests with: MOCKINGBIRD_ENABLED=1 {python} -m pytest", out)

    def test_install_without_venv_installs_global_hook(self):
        hook_install, global_install, out = self._install_hook([])
        global_install.assert_called_once_with("install")
        hook_install.assert_not_called()
        self.assertIn("No venv python found", out)
        self.assertIn("Open a new terminal", out)

    def test_setup_alias_installs_via_main(self):
        python = self.root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        hook_install, global_install, _out = self._install_hook(["setup"], via_main=True)
        hook_install.assert_called_once_with("install", str(python))
        global_install.assert_not_called()

    def test_install_with_two_args_exits(self):
        with (
            patch.object(cli, "hook") as hook_install,
            patch.object(cli, "hook_global") as global_install,
            self.assertRaises(SystemExit),
        ):
            cli.install_hook(["a", "b"])
        hook_install.assert_not_called()
        global_install.assert_not_called()

    def test_update_uses_only_release_tag_and_pins_payloads(self):
        urls = []

        def download(url, **_):
            urls.append(url)
            return io.BytesIO(b'{"tag_name":"v99.0.0"}' if len(urls) == 1 else b"VERSION=99.0.0\n")

        with (
            patch("urllib.request.urlopen", side_effect=download),
            patch.dict(os.environ, MOCKINGBIRD_SRC="untrusted", MOCKINGBIRD_BASE="untrusted"),
            patch.object(cli.subprocess, "run") as run,
            self.assertRaises(SystemExit) as exit_status,
        ):
            run.return_value.returncode = 0
            cli.update()
        self.assertEqual(exit_status.exception.code, 0)
        self.assertTrue(urls[0].endswith("/releases/latest"))
        self.assertTrue(urls[1].endswith("/v99.0.0/install.sh"))
        self.assertNotIn("MOCKINGBIRD_SRC", run.call_args.kwargs["env"])
        self.assertTrue(run.call_args.kwargs["env"]["MOCKINGBIRD_BASE"].endswith("/v99.0.0"))

    def test_update_rejects_invalid_tag_or_mismatched_installer(self):
        for tag, script in (("main", "VERSION=99.0.0"), ("v99.0.0", "VERSION=1.0.0")):
            with (
                self.subTest(tag=tag),
                patch(
                    "urllib.request.urlopen",
                    side_effect=[io.BytesIO(json.dumps({"tag_name": tag}).encode()), io.BytesIO(script.encode())],
                ),
                patch.object(cli.subprocess, "run") as run,
                self.assertRaises(SystemExit),
            ):
                cli.update()
            run.assert_not_called()

    def test_legacy_selftest(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_") and k != "MOCKINGBIRD_ENABLED"}
        result = subprocess.run(
            [sys.executable, str(BRIDGE), "selftest"], env=env, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cache_isolates_backend_effort_api_and_namespace(self):
        key = store.request_key(self.req, "anthropic")
        self.assertEqual(key, store.request_key({**self.req, "stream": True}, "anthropic"))
        self.assertNotEqual(key, store.request_key(self.req, "openai"))
        for command in (agent.auto_cmd("codex"), agent.auto_cmd("sonnet[low]"), agent.auto_cmd("sonnet[high]")):
            with patch.object(state, "AUTO", command):
                self.assertNotEqual(key, store.request_key(self.req, "anthropic"))
        with patch.object(state, "NAMESPACE", "fixture-v1"):
            self.assertNotEqual(key, store.request_key(self.req, "anthropic"))
            with patch.object(state, "AUTO", agent.auto_cmd("sonnet[low]")):
                low = store.request_key(self.req, "anthropic")
            with patch.object(state, "AUTO", agent.auto_cmd("sonnet[high]")):
                self.assertNotEqual(low, store.request_key(self.req, "anthropic"))

    def test_offline_replay_hit_and_miss_never_generate(self):
        with patch.object(agent, "run_auto", return_value={"text": "saved"}):
            answers.get_answer("anthropic", "/v1/messages", self.req, "record", None)
        state.REPLAY = True
        with patch.object(agent, "run_auto", side_effect=AssertionError("must be offline")):
            self.assertEqual(
                answers.get_answer("anthropic", "/v1/messages", self.req, "hit", None), ({"text": "saved"}, "CACHE")
            )
            miss, _ = answers.get_answer("anthropic", "/v1/messages", {**self.req, "max_tokens": 9}, "miss", None)
        self.assertEqual(miss["status"], 409)

    def test_offline_real_replays_and_never_forwards_a_miss(self):
        state.REAL = True
        url = self.server()
        with patch.object(server, "forward", return_value=(200, "application/json", b'{"text":"saved"}')):
            self.post(url, self.req)
        # Wait for the cache writer before changing modes (the response is sent first).
        with store.cache_lock(store.live_key(self.req, "https://api.anthropic.com", "/v1/messages")):
            state.REPLAY = True
        with patch.object(server, "forward", side_effect=AssertionError("must be offline")):
            self.assertEqual(self.post(url, self.req), {"text": "saved"})
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(url, {**self.req, "max_tokens": 9})
        self.assertEqual(error.exception.code, 409)
        error.exception.close()

    def test_real_cache_isolates_azure_deployment_and_api_version(self):
        a = store.live_key(
            self.req, "https://example.openai.azure.com", "/openai/deployments/a/chat/completions?api-version=1"
        )
        for path in (
            "/openai/deployments/b/chat/completions?api-version=1",
            "/openai/deployments/a/chat/completions?api-version=2",
        ):
            self.assertNotEqual(a, store.live_key(self.req, "https://example.openai.azure.com", path))

    def test_replay_rejects_disabled_cache_and_redaction(self):
        for settings in ({"CACHE": None}, {"REDACT": True}):
            with self.subTest(settings=settings), patch.multiple(state, **settings), self.assertRaises(SystemExit):
                cli.configure(["--replay"])

    def test_scripted_errors_malformed_body_delay_and_exhaustion(self):
        state.FAULTS = [{"status": 429, "error": "rate limited"}, {"body": "not-json"}, {"delay": 0.03}]
        url = self.server()
        with patch.object(agent, "run_auto", return_value={"text": "normal"}) as auto:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(url, self.req)
            self.assertEqual(error.exception.code, 429)
            self.assertIn(b"rate limited", error.exception.read())
            error.exception.close()
            with self.assertRaises(ValueError):
                self.post(url, self.req)
            start = time.monotonic()
            self.assertEqual(self.post(url, self.req)["content"][0]["text"], "normal")
            self.assertGreaterEqual(time.monotonic() - start, 0.03)
            self.post(url, self.req)  # normal replay after fault steps run out
        self.assertEqual(auto.call_count, 1)

    def test_fault_file_validation(self):
        path = self.root / "faults.json"
        for bad in (
            {},
            [1],
            [{"delay": -1}],
            [{"delay": float("nan")}],
            [{"status": 100}],
            [{"body": {}}],
            [{"body": "x", "error": "y"}],
            [{"unknown": 1}],
        ):
            path.write_text(json.dumps(bad))
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                cli.configure(["--faults", str(path)])
        path.write_text('[{"delay": 0.1}, {"status": 503}, {"body": "invalid JSON"}]')
        cli.configure(["--faults", str(path)])
        self.assertEqual(len(state.FAULTS), 3)

    def runner(self, code, *options):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_") and k != "MOCKINGBIRD_ENABLED"}
        env.update(BRIDGE_CACHE=str(self.root / "cache"), XDG_STATE_HOME=str(self.root / "state"))
        return subprocess.run(
            [sys.executable, str(BRIDGE), "run", *options, "--", sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_runner_scopes_routing_preserves_exit_and_stops_bridge(self):
        code = (
            "import os,json,sys; print(json.dumps({k:os.environ[k] for k in "
            '["OPENAI_BASE_URL","MOCKINGBIRD_STATE","PYTHONPATH","OPENAI_API_KEY"]})); sys.exit(7)'
        )
        state_before = state.STATE.read_bytes() if state.STATE.exists() else None
        result = self.runner(code, "--auto", "true")
        self.assertEqual(result.returncode, 7, result.stderr)
        env = json.loads(result.stdout)
        self.assertEqual(env["OPENAI_API_KEY"], "bridge-dummy")
        self.assertFalse(Path(env["MOCKINGBIRD_STATE"]).exists())
        self.assertFalse(Path(env["PYTHONPATH"].split(os.pathsep)[0]).exists())
        with self.assertRaises(OSError):
            urllib.request.urlopen(env["OPENAI_BASE_URL"].removesuffix("/v1") + "/health", timeout=1)
        self.assertEqual(state.STATE.read_bytes() if state.STATE.exists() else None, state_before)

    def test_runner_hook_redirects_hardcoded_provider_urls(self):
        (self.root / "httpx.py").write_text("""
class Client:
    def send(self, request, **kw):
        return request.url.host
class AsyncClient:
    async def send(self, request, **kw):
        return request.url.host
""")
        code = f"""
import sys, asyncio
sys.path.insert(0, {str(self.root)!r})
import httpx
class URL:
    host, scheme, port = "api.openai.com", "https", None
    def copy_with(self, **kw):
        return type("URL", (), kw)()
class Request:
    url, headers = URL(), {{}}
assert httpx.Client().send(Request()) == "127.0.0.1"
assert asyncio.run(httpx.AsyncClient().send(Request())) == "127.0.0.1"
"""
        result = self.runner(code, "--auto", "true")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hook_only_keeps_https_endpoint_and_blocks_provider_fallback(self):
        code = """
import os
from unittest.mock import patch
from urllib.parse import urlsplit
import mockingbird_hook as hook
endpoint = os.environ["AZURE_OPENAI_ENDPOINT"]
assert endpoint == "https://synthetic.openai.azure.com"
assert os.environ["AZURE_OPENAI_API_KEY"] == "bridge-dummy"
url = endpoint + "/openai/v1/responses"
headers = {}
assert urlsplit(hook._redirect_url(url, headers)).hostname == "127.0.0.1"
assert headers["x-mockingbird-upstream"] == endpoint
assert hook._redirect_url("https://example.test", {}) == "https://example.test"
with patch.object(hook, "bridge_port", return_value=None):
    try:
        hook._redirect_url(url, {})
    except ConnectionError:
        pass
    else:
        raise AssertionError("provider fallback should be blocked")
"""
        with patch.dict(os.environ, {"AZURE_OPENAI_ENDPOINT": "https://synthetic.openai.azure.com"}):
            result = self.runner(code, "--auto", "true", "--hook-only")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_project_opt_in_is_scoped_and_private_runs_ignore_it(self):
        env = {k: v for k, v in os.environ.items() if k != "BRIDGE_STATE"}
        code = (
            "from unittest.mock import patch; from mockingbird.cli import project_bridge; "
            "from pathlib import Path; "
            "assert project_bridge() is None; "
            'Path(".mockingbird.json").write_text(\'{"auto_route": "azure-openai"}\'); '
            'assert project_bridge() == Path.cwd() / ".llm-bridge/active.json"; '
            'p = patch.dict("os.environ", {"BRIDGE_STATE": "private.json"}); p.start(); '
            "assert project_bridge() is None"
        )
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [sys.executable, "-c", code], env=env, cwd=self.root, capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_project_serve_removes_empty_registration_folder_on_exit(self):
        folder = self.root / "project"
        folder.mkdir()
        (folder / ".mockingbird.json").write_text('{"auto_route": "azure-openai"}')
        active = folder / ".llm-bridge" / "active.json"
        (folder / ".llm-bridge" / "queue").mkdir(parents=True)
        (folder / ".llm-bridge" / "claimed").mkdir()
        (folder / ".llm-bridge" / "answers").mkdir()
        (folder / ".llm-bridge" / ".gitignore").write_text("*\n")
        seen = []

        class StubServer:
            server_port = 8787

            def serve_forever(self):
                seen.append(active.exists())
                raise KeyboardInterrupt

            def shutdown(self):
                pass

        env = {k: v for k, v in os.environ.items() if k != "BRIDGE_STATE"}
        previous = os.getcwd()
        os.chdir(folder)
        try:
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(server, "serve", return_value=StubServer()),
                patch.object(cli.log, "log"),
                patch.multiple(state, AUTO="", PROJECT_SESSION=""),
            ):
                cli.main(["serve", "--plain"])
        finally:
            os.chdir(previous)
        self.assertEqual(seen, [True])
        self.assertFalse((folder / ".llm-bridge").exists())
        self.assertTrue((folder / ".mockingbird.json").exists())

    def test_cleanup_removes_only_known_legacy_bridge_contents(self):
        known = self.root / "known"
        (known / "queue").mkdir(parents=True)
        (known / "claimed").mkdir()
        (known / "answers").mkdir()
        (known / ".gitignore").write_text("*\n")
        cli.remove_bridge_dir(known)
        self.assertFalse(known.exists())

        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / ".gitignore").write_text("*\n")
        (foreign / "notes.txt").write_text("keep me")
        cli.remove_bridge_dir(foreign)
        self.assertEqual((foreign / ".gitignore").read_text(), "*\n")
        self.assertEqual((foreign / "notes.txt").read_text(), "keep me")

    def test_project_only_forwards_to_configured_azure_host(self):
        with (
            patch.object(state, "PROJECT_SESSION", "project"),
            patch.dict(os.environ, BRIDGE_UPSTREAM_OPENAI="https://override.example"),
        ):
            endpoint = "https://test-deployment.openai.azure.com"
            self.assertEqual(server.upstream_for("openai", {"x-mockingbird-upstream": endpoint}), endpoint)
            self.assertIsNone(server.upstream_for("openai", {}))
            self.assertIsNone(server.upstream_for("openai", {"x-mockingbird-upstream": "https://api.openai.com"}))
            self.assertIsNone(server.upstream_for("anthropic", {"x-mockingbird-upstream": endpoint}))

    def test_project_defaults_to_real_but_keeps_cache_and_explicit_modes(self):
        cache = state.CACHE
        for args, real, spec, command in (
            ([], True, None, ""),
            (["--model", "sonnet"], False, "sonnet", agent.auto_cmd("sonnet")),
            (["--auto", "custom"], False, None, "custom"),
        ):
            with self.subTest(args=args), patch.multiple(state, REAL=False, AUTO="", CACHE=cache):
                self.assertEqual(cli.configure(args, default_real=True), (spec, False))
                self.assertEqual((state.REAL, state.AUTO, state.CACHE), (real, command, cache))

    def test_runner_command_and_missing_command(self):
        result = self.runner('import sys; print("command ran")', "--auto", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("command ran", result.stdout)
        with self.assertRaises(SystemExit):
            cli.run_command(["--"])

    def test_runner_passes_command_help_without_intercepting_it(self):
        result = subprocess.run(
            [sys.executable, str(BRIDGE), "run", "--auto", "true", "--", sys.executable, "--help"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PYTHONPATH", result.stdout)

    def test_runner_chains_custom_startup_without_recursing_into_global_hook(self):
        legacy, custom = self.root / "legacy-hook", self.root / "custom-startup"
        legacy.mkdir()
        custom.mkdir()
        # Reproduce the old hook's chaining algorithm: it would find and re-enter the runner hook.
        (legacy / "sitecustomize.py").write_text("""# mockingbird: old global hook
import importlib.machinery, importlib.util, os, sys
rest = [p for p in sys.path if os.path.abspath(p or os.curdir) != os.path.dirname(__file__)]
spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
if spec and spec.loader:
    spec.loader.exec_module(importlib.util.module_from_spec(spec))
""")
        (custom / "sitecustomize.py").write_text('import os; os.environ["CUSTOM_STARTUP_RAN"] = "1"\n')
        with patch.dict(os.environ, PYTHONPATH=os.pathsep.join([str(legacy), str(custom)])):
            result = self.runner('import os; assert os.environ.get("CUSTOM_STARTUP_RAN") == "1"', "--auto", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("RecursionError", result.stderr)

    def test_scripted_delay_can_trigger_a_client_timeout(self):
        import socket

        state.FAULTS = [{"delay": 0.1, "status": 503}]
        url = self.server()
        request = urllib.request.Request(url + "/v1/messages", json.dumps(self.req).encode())
        with self.assertRaises(socket.timeout):
            urllib.request.urlopen(request, timeout=0.02)

    def test_http_body_size_and_length_are_validated_before_reading(self):
        import http.client
        from urllib.parse import urlsplit

        url = urlsplit(self.server())
        for size, expected in ((str(33 * 1024 * 1024), 413), ("-1", 400), ("invalid", 400)):
            with self.subTest(size=size):
                connection = http.client.HTTPConnection(url.hostname, url.port, timeout=2)
                try:
                    connection.request("POST", "/v1/messages", body=b"", headers={"Content-Length": size})
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    response.read()
                finally:
                    connection.close()

    def test_runner_cleans_up_after_interrupt(self):
        import signal

        env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
        env["XDG_STATE_HOME"] = str(self.root / "state")
        ready = self.root / "ready"
        code = f'import os,time; from pathlib import Path; Path({str(ready)!r}).write_text(os.environ["MOCKINGBIRD_STATE"]); time.sleep(60)'
        process = subprocess.Popen(
            [sys.executable, str(BRIDGE), "run", "--auto", "true", "--", sys.executable, "-c", code],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGINT)
            self.assertEqual(process.wait(timeout=10), 130)
            self.assertFalse(Path(ready.read_text()).exists())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


if __name__ == "__main__":
    unittest.main()
