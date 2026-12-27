import json
from io import BytesIO
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from app import rewind


class DemoTests(unittest.TestCase):
    def test_real_patches(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "test_deadline.py").write_bytes((rewind.SEED / "test_deadline.py").read_bytes())
            for strategy, expected in (("fixed", False), ("offset", True), ("subtract", True)):
                with self.subTest(strategy=strategy):
                    (repo / "deadline.py").write_text(rewind.patch(strategy)[0])
                    passed, output = rewind.run_tests(repo)
                    self.assertEqual(passed, expected)
                    self.assertIn("test_western_deadline_crosses_midnight ... ok", output)
                    if not passed:
                        self.assertIn("test_utc_stays_put ... FAIL", output)
                        self.assertIn("test_half_hour_offset ... FAIL", output)


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env = {"REWIND_DATA": temp.name}
        self.agent = self.open_agent()

    def open_agent(self):
        agent = rewind.make_agent(self.env)
        self.addCleanup(agent.lock.close)
        return agent

    def wait(self, agent):
        end = time.monotonic() + 5
        while agent.busy and time.monotonic() < end:
            time.sleep(.01)
        self.assertFalse(agent.busy)

    def finish(self, agent, resume=False):
        self.assertEqual(agent.start(resume), 202)
        self.wait(agent)

    def live_gateway(self):
        comments = []

        def github(url, payload=None):
            if url.endswith("/issues/7"):
                return {"number": 7}
            if url.endswith("/comments") and payload:
                comments.append({"id": len(comments) + 1, "body": payload["body"]})
                return comments[-1]
            if url.endswith("/comments?per_page=100&page=1"):
                return comments
            raise AssertionError(url)

        self.env.update(REWIND_MODE="live", REWIND_ISSUE="demo/project/7",
                        REWIND_GATEWAY_BASE="https://gateway", REWIND_GITHUB_CONN="gh",
                        REWIND_OPENROUTER_CONN="or")
        return rewind.Gateway.discover(self.env, github), comments

    def test_complete_loop_and_replay(self):
        agent = self.agent
        phases = []
        transition = agent.transition

        def track(phase, **changes):
            phases.append(phase)
            transition(phase, **changes)

        agent.transition = track
        self.finish(agent)
        self.assertEqual(phases, ["IDLE", "PLANNED", "CHECKPOINTED", "APPLIED", "TESTED",
                                  "JOURNALED", "RESTORING", "RETRY", "PLANNED",
                                  "CHECKPOINTED", "APPLIED", "TESTED", "DONE"])
        status = self.open_agent().status()
        first, second = status["attempts"]
        self.assertTrue(first["restored"])
        self.assertFalse(first["passed"])
        self.assertTrue(second["passed"])
        self.assertEqual(second["strategy"], "offset")
        self.assertEqual(status["calls"], 0)
        self.assertEqual(status["gateway"], "MOCK")
        self.assertEqual(status["checkpoints"], "LOCAL-SIM")

    def test_wake_reads_external_journal(self):
        agent = self.agent
        restore = agent.snapshots.restore

        def restart(checkpoint, marker):
            restore(checkpoint, marker)
            return False

        agent.snapshots.restore = restart
        self.finish(agent)
        fresh = self.open_agent()
        self.assertEqual(fresh.state["phase"], "PLANNED")
        self.assertEqual(fresh.state["attempts"][0]["output"], "")
        self.assertEqual((fresh.repo / "deadline.py").read_bytes(), (rewind.SEED / "deadline.py").read_bytes())
        entry = fresh.gateway.recall(fresh.state["run"], 1)
        self.assertEqual(entry["lesson"], rewind.LESSON)
        self.assertIn("FAILED", entry["output"])
        self.assertIn("timedelta", entry["diff"])
        self.finish(fresh, resume=True)
        self.assertEqual(fresh.state["phase"], "DONE")
        self.assertEqual(fresh.state["attempts"][0]["output"], entry["output"])
        self.assertEqual(len(rewind.load(fresh.gateway.transport.path, [])), 1)

    def test_journal_write_required_before_restore(self):
        agent = self.agent
        agent.gateway.publish = Mock(side_effect=OSError)
        agent.snapshots.restore = Mock()
        with self.assertLogs(level="ERROR"):
            self.finish(agent)
        agent.snapshots.restore.assert_not_called()
        self.assertEqual(agent.state["phase"], "ERROR")

    def test_resume_after_comment_before_journaled(self):
        agent = self.agent
        publish = agent.gateway.publish

        def crash_after_write(record):
            publish(record)
            raise SystemExit

        agent.gateway.publish = crash_after_write
        self.finish(agent)
        fresh = self.open_agent()
        self.assertEqual(fresh.state["phase"], "TESTED")
        fresh.gateway.publish = Mock()
        self.finish(fresh, resume=True)
        fresh.gateway.publish.assert_not_called()
        self.assertEqual(fresh.state["phase"], "DONE")
        self.assertTrue(fresh.state["attempts"][0]["restored"])
        self.assertEqual(len(rewind.load(fresh.gateway.transport.path, [])), 1)

    def test_recover_interrupted_local_swap(self):
        for siblings in (("failed", "restored"), ("failed",), ("restored",)):
            with self.subTest(siblings=siblings):
                self.env["REWIND_DATA"] = str(self.agent.root / "-".join(siblings))
                agent = self.open_agent()
                adapter = agent.snapshots

                def interrupt(checkpoint, marker):
                    if "restored" in siblings:
                        shutil.copytree(adapter.snapshots / checkpoint, adapter.staging)
                    agent.workspace.rename(adapter.old)
                    if "failed" not in siblings:
                        shutil.rmtree(adapter.old)
                    raise SystemExit

                adapter.restore = interrupt
                self.finish(agent)
                self.assertFalse(agent.workspace.exists())
                fresh = self.open_agent()
                self.assertEqual(fresh.state["run"], agent.state["run"])
                self.assertEqual(fresh.state["phase"], "PLANNED" if "restored" in siblings else "RESTORING")
                self.finish(fresh, resume=True)
                self.assertEqual(fresh.state["phase"], "DONE")
                self.assertEqual(fresh.state["runs_today"], 1)
                self.assertFalse(adapter.staging.exists())
                self.assertFalse(adapter.old.exists())

    def test_restore_cleans_stale_siblings(self):
        adapter = self.agent.snapshots
        for directory in (adapter.old, adapter.staging):
            directory.mkdir()
            (directory / "partial").touch()
        self.finish(self.agent)
        self.assertEqual(self.agent.state["phase"], "DONE")
        self.assertFalse(adapter.old.exists())
        self.assertFalse(adapter.staging.exists())

    def test_daily_limit_persists_and_resets_at_utc_midnight(self):
        self.assertEqual(self.agent.runs_per_day, 12)
        self.env.update(REWIND_RUNS_PER_DAY="2", REWIND_COOLDOWN="0")
        with patch.object(rewind.time, "time", return_value=2 * 86400 - 10) as clock:
            agent = self.open_agent()
            self.finish(agent)
            self.assertEqual(agent.state["runs_today"], 1)
            self.finish(self.open_agent())
            fresh = self.open_agent()
            self.assertEqual(fresh.state["runs_today"], 2)
            self.assertEqual(fresh.start(), 429)
            self.assertEqual(fresh.status()["cooldown"], 10)
            clock.return_value = 2 * 86400
            self.finish(fresh)
            self.assertEqual(fresh.state["runs_today"], 1)

    def test_live_cooldown_and_model_opt_in(self):
        for flag, cooldown, expected, calls in ((None, "0", 900, 0), ("true", "120", 900, 0),
                                                 ("1", "1200", 1200, 2)):
            with self.subTest(flag=flag):
                self.env.update(REWIND_COOLDOWN=cooldown,
                                REWIND_DATA=str(self.agent.root / str(flag)))
                if flag is not None:
                    self.env["REWIND_PUBLIC_MODEL"] = flag
                gateway, _ = self.live_gateway()
                gateway.suggest = Mock(side_effect=["fixed", "offset"])
                with patch.object(rewind.Gateway, "discover", return_value=gateway), \
                        patch.object(rewind.shutil, "which", return_value=None), \
                        patch.object(rewind.time, "time", return_value=1000):
                    agent = self.open_agent()
                    self.assertEqual(agent.mode, "LIVE")
                    self.assertEqual(agent.cooldown, expected)
                    self.assertEqual(agent.status()["model"], "OpenRouter" if calls else "Built-in")
                    self.finish(agent)
                    self.assertEqual(agent.state["phase"], "DONE")
                    self.assertEqual(gateway.suggest.call_count, calls)
                    self.assertEqual(self.open_agent().start(), 429)

    def test_sprite_restore_rewinds_data_and_wake_recalls_github(self):
        disk = self.agent.root / "sprite"
        self.env.update(REWIND_DATA=str(disk / "data"), REWIND_RUNS_PER_DAY="1")
        gateway, comments = self.live_gateway()
        checkpoints = {}

        def sprite_env(args, **kwargs):
            self.assertEqual(args[:2], ["sprite-env", "checkpoints"])
            command = args[2]
            if command == "create":
                checkpoint = f"v{len(checkpoints) + 1}"
                checkpoints[checkpoint] = args[4]
                shutil.copytree(disk, self.agent.root / checkpoint)
                captured = rewind.load(agent.path, {})
                self.assertEqual(captured["phase"], "PLANNED")
                return "Checkpoint created: " + checkpoint
            if command == "list":
                return "\n".join(f"{key} {value}" for key, value in checkpoints.items())
            self.assertEqual(args[2:], ["restore", "v1"])
            self.assertEqual(rewind.load(agent.path, {})["phase"], "RESTORING")
            self.assertEqual(len(comments), 1)
            shutil.rmtree(disk)
            shutil.copytree(self.agent.root / "v1", disk)
            return ""

        with patch.object(rewind.Gateway, "discover", return_value=gateway), \
                patch.object(rewind.shutil, "which", return_value="sprite-env"), \
                patch.object(rewind.subprocess, "check_output", side_effect=sprite_env):
            agent = self.open_agent()
            self.finish(agent)
            fresh = self.open_agent()
            self.assertEqual(fresh.state["phase"], "PLANNED")
            self.assertEqual(fresh.state["attempts"][0]["output"], "")
            self.assertEqual((fresh.repo / "deadline.py").read_bytes(), (rewind.SEED / "deadline.py").read_bytes())
            self.finish(fresh, resume=True)
            self.assertEqual(fresh.state["phase"], "DONE")
            first, second = fresh.state["attempts"]
            self.assertTrue(first["restored"])
            self.assertIn("FAILED", first["output"])
            self.assertEqual(first["lesson"], rewind.LESSON)
            self.assertTrue(second["passed"])
            self.assertEqual(len(comments), 1)
            self.assertEqual(fresh.state["runs_today"], 1)
            self.assertEqual(fresh.state["calls"], 0)

    def test_lock_and_cooldown_across_instances(self):
        agent = self.agent
        other = self.open_agent()
        started = threading.Event()
        release = threading.Event()

        def hold():
            started.set()
            release.wait(5)

        agent.gateway.read_issue = hold
        self.assertEqual(agent.start(), 202)
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(agent.start(), 409)
            self.assertEqual(other.start(), 409)
        finally:
            release.set()
        self.wait(agent)
        self.assertEqual(other.start(), 429)
        self.assertGreater(other.status()["cooldown"], 0)

    def test_attempt_and_call_limits(self):
        self.env["REWIND_PUBLIC_MODEL"] = "1"
        agent = self.open_agent()
        agent.gateway.router = "mock://gateway/router"
        agent.gateway.suggest = Mock(side_effect=["fixed", "offset", "subtract"])
        failure = (False, "test_utc_stays_put ... FAIL\nFAILED (failures=1)")
        with patch.object(rewind, "run_tests", return_value=failure):
            self.finish(agent)
        self.assertEqual(agent.state["phase"], "DONE")
        self.assertEqual(agent.state["calls"], 3)
        self.assertEqual(agent.gateway.suggest.call_count, 3)
        self.assertEqual(agent.gateway.suggest.call_args_list[1].args[0], rewind.LESSON)
        self.assertEqual([a["strategy"] for a in agent.state["attempts"]], ["fixed", "offset", "subtract"])
        self.assertTrue(all(a["restored"] for a in agent.state["attempts"]))

    def test_foreign_snapshot_and_unlocked_execution_rejected(self):
        with self.assertRaises(RuntimeError):
            self.agent.advance()
        with self.assertRaises(ValueError):
            self.agent.snapshots.restore("local-" + "a" * 32, "b" * 32)

    def test_stale_comments_do_not_drive_new_run(self):
        self.agent.cooldown = 0
        self.finish(self.agent)
        self.finish(self.agent)
        self.assertEqual(self.agent.state["attempts"][0]["strategy"], "fixed")
        self.assertEqual(len(rewind.load(self.agent.gateway.transport.path, [])), 2)

    def test_http_smoke(self):
        server = SimpleNamespace(agent=self.agent, page=(rewind.APP / "index.html").read_bytes())

        def request(method, path, expected, body=b""):
            stream = Mock()
            stream.makefile.return_value = BytesIO(
                f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
                f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            rewind.Handler(stream, ("local", 0), server)
            response = b"".join(call.args[0] for call in stream.sendall.call_args_list)
            headers, content = response.split(b"\r\n\r\n", 1)
            self.assertEqual(int(headers.split()[1]), expected)
            return content

        self.assertIn(b"Run the demo", request("GET", "/", 200))
        self.assertEqual(json.loads(request("GET", "/healthz", 200))["gateway"], "MOCK")
        request("POST", "/run", 400, b"unexpected")
        request("POST", "/run", 202)
        self.wait(self.agent)
        status = json.loads(request("GET", "/status", 200))
        self.assertEqual(status["phase"], "DONE")
        self.assertEqual([item["passed"] for item in status["attempts"]], [False, True])
        request("POST", "/run", 429)
        request("GET", "/workspace/state.json", 404)
        self.env["REWIND_RUNS_PER_DAY"] = "1"
        server.agent = self.open_agent()
        with patch.object(rewind.time, "time", return_value=server.agent.state["until"]):
            request("POST", "/run", 429)


class GatewayTests(unittest.TestCase):
    def test_openrouter_path_override(self):
        env = {"REWIND_ISSUE": "demo/project/7", "REWIND_GATEWAY_BASE": "https://gateway",
               "REWIND_GITHUB_CONN": "gh", "REWIND_OPENROUTER_CONN": "or",
               "REWIND_OPENROUTER_PATH": "/api/v1/chat/completions"}
        transport = Mock(return_value={"choices": [{"message": {"content": "offset"}}]})
        gateway = rewind.Gateway.discover(env, transport)
        gateway.suggest("")
        self.assertEqual(transport.call_args.args[0], "https://gateway/or/api/v1/chat/completions")
        env["REWIND_OPENROUTER_PATH"] = "https://other.invalid"
        with self.assertRaises(ValueError):
            rewind.Gateway.discover(env, transport)

    def test_discovery_and_requests(self):
        base = rewind.BASES[1]
        listing = {"connections": [
            {"provider": "github", "gateway_base_url": base + "/github/gh"},
            {"provider": "openrouter", "connection_id": "or"}]}
        transport = Mock(side_effect=[OSError(), listing, {"number": 7},
                                      {"choices": [{"message": {"content": "offset"}}]}])
        gateway = rewind.Gateway.discover({"REWIND_ISSUE": "demo/project/7", "REWIND_MODEL": "small"}, transport)
        gateway.read_issue()
        self.assertEqual(gateway.suggest(rewind.LESSON), "offset")
        urls = [call.args[0] for call in transport.call_args_list]
        self.assertEqual(urls, [rewind.BASES[0] + "/list", base + "/list",
                                base + "/github/gh/repos/demo/project/issues/7", base + "/or/v1/chat/completions"])
        payload = transport.call_args.args[1]
        self.assertEqual(payload["model"], "small")
        self.assertLessEqual(payload["max_tokens"], 400)
        self.assertIn(rewind.LESSON, payload["messages"][0]["content"])

    def test_override_and_comments(self):
        transport = Mock()
        env = {"REWIND_ISSUE": "demo/project/7", "REWIND_GATEWAY_BASE": "https://example.invalid/gateway",
               "REWIND_GITHUB_CONN": "gh", "REWIND_OPENROUTER_CONN": "or"}
        gateway = rewind.Gateway.discover(env, transport)
        record = {"run": "demo", "attempt": 1}
        body = rewind.PREFIX + json.dumps(record, sort_keys=True)
        transport.side_effect = [{"id": 1, "body": body}, [{"body": "unrelated"}, {"body": body}]]
        gateway.publish(record)
        self.assertEqual(gateway.recall("demo", 1), record)
        url = env["REWIND_GATEWAY_BASE"] + "/gh/repos/demo/project/issues/7/comments"
        self.assertEqual(transport.call_args_list[0].args, (url, {"body": body}))
        self.assertEqual(transport.call_args_list[1].args, (url + "?per_page=100&page=1",))

    def test_http_request_has_no_authorization(self):
        with patch.object(rewind.request, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"number":7}'
            rewind.http_json("https://example.invalid/issue")
            req = opener.return_value.open.call_args.args[0]
            self.assertFalse(req.has_header("Authorization"))
            self.assertEqual(req.get_method(), "GET")

    def test_live_missing_connector_fails_closed(self):
        with self.assertRaises(ValueError):
            rewind.Gateway.discover({"REWIND_ISSUE": "demo/project/7"},
                                    Mock(return_value={"connections": []}))

    def test_sprite_commands_and_ownership(self):
        adapter = rewind.SpriteSnapshots()
        marker = "a" * 32
        adapter.command = Mock(side_effect=["Checkpoint created: v4", "v4 rewind-" + marker, ""])
        checkpoint = adapter.create(marker)
        self.assertFalse(adapter.restore(checkpoint, marker))
        self.assertEqual(adapter.command.call_args.args, ("restore", "v4"))
        adapter.command = Mock(return_value="v5 unrelated")
        with self.assertRaises(ValueError):
            adapter.restore("v5", marker)
        adapter.command.assert_called_once_with("list")
