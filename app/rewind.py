"""Rewind's fixed deadline demo. Run with python3 app/rewind.py."""
import difflib
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request
from urllib.parse import urlsplit
from uuid import uuid4

APP = Path(__file__).resolve().parent
SEED = APP / "demo_repo"
MAX_ATTEMPTS = 3
MAX_CALLS = 3
DAY_SECONDS = 86400
DEFAULT_ROUTER_PATH = "/v1/chat/completions"
BASES = ("http://sprite.internal/v1/gateway", "https://api.sprites.dev/v1/gateway")
MOCK_ISSUE = "/repos/rewind/demo/issues/7"
PREFIX = "Rewind failure "
LESSON = "A fixed shift moves UTC deadlines. Use each timestamp's UTC offset."
STRATEGIES = {
    "fixed": ("Add nine hours", "return deadline.replace(tzinfo=timezone.utc) + timedelta(hours=9)"),
    "offset": ("Respect each UTC offset", "return deadline.astimezone(timezone.utc)"),
    "subtract": ("Subtract the UTC offset", "return (deadline - deadline.utcoffset()).replace(tzinfo=timezone.utc)"),
}


def save(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(value, file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def patch(strategy):
    original = (SEED / "deadline.py").read_text()
    edited = original.replace("return deadline.replace(tzinfo=timezone.utc)", STRATEGIES[strategy][1])
    if strategy == "fixed":
        edited = edited.replace("import datetime, timezone", "import datetime, timezone, timedelta")
    diff = "".join(difflib.unified_diff(
        original.splitlines(True), edited.splitlines(True),
        "a/deadline.py", "b/deadline.py", n=1))
    return edited, diff


class MockGateway:
    """The mock issue store is deliberately outside the checkpoint directory."""

    def __init__(self, path):
        self.path = path

    def __call__(self, url, payload=None):
        if url.endswith(MOCK_ISSUE) and payload is None:
            return {"number": 7, "title": "Convert contest deadlines to UTC"}
        if url.endswith(MOCK_ISSUE + "/comments"):
            comments = load(self.path, [])
            if payload is None:
                return comments
            comment = {"id": len(comments) + 1, "body": payload["body"]}
            save(self.path, comments + [comment])
            return comment
        if url.endswith("/v1/chat/completions") and payload:
            return {"choices": [{"message": {"content": "offset"}}]}
        raise ValueError("Unknown mock route")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def http_json(url, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = request.Request(url, data, {"Content-Type": "application/json", "Accept": "application/json"})
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=20) as response:
        return json.loads(response.read(2_000_000))


class Gateway:
    def __init__(self, transport, issue, github, router=None, model=None, router_path=DEFAULT_ROUTER_PATH):
        if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)+", router_path):
            raise ValueError("Invalid OpenRouter path")
        self.transport = transport
        self.issue = issue
        self.github = github + issue
        self.router = router
        self.router_path = router_path
        self.model = model or "openai/gpt-4o-mini"

    @staticmethod
    def endpoint(base, connection):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", connection):
            raise ValueError("Invalid connection ID")
        return base + "/" + connection

    @classmethod
    def discover(cls, env, transport=http_json):
        issue = env["REWIND_ISSUE"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+/[1-9][0-9]*", issue):
            raise ValueError("Expected owner/repo/number")
        owner, repo, number = issue.split("/")
        if repo in (".", ".."):
            raise ValueError("Invalid repository")
        github = env.get("REWIND_GITHUB_CONN")
        router = env.get("REWIND_OPENROUTER_CONN")
        override = env.get("REWIND_GATEWAY_BASE")
        connections = []
        for base in ([override.rstrip("/")] if override else BASES):
            parts = urlsplit(base)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
                raise ValueError("Invalid gateway base")
            if override and github and router:
                break
            try:
                connections = transport(base + "/list")["connections"]
                break
            except (OSError, ValueError, KeyError):
                if override or base == BASES[-1]:
                    raise
        else:
            raise RuntimeError("No gateway")

        def find(provider, configured):
            matches = [entry for entry in connections
                       if entry.get("provider", entry.get("provider_id")) == provider]
            if configured:
                matches = [entry for entry in matches if configured in (
                    entry.get("id"), entry.get("connection_id"),
                    entry.get("gateway_base_url", "").rstrip("/").split("/")[-1])]
            if len(matches) > 1:
                raise ValueError("Ambiguous connector")
            if matches:
                entry = matches[0]
                url = entry.get("gateway_base_url", "").rstrip("/")
                if url.startswith(base + "/") and re.fullmatch(r"[A-Za-z0-9_/-]+", url[len(base)+1:]):
                    return url
                configured = entry.get("connection_id") or entry.get("id")
            return cls.endpoint(base, configured) if configured else None

        issue = f"/repos/{owner}/{repo}/issues/{number}"
        github_url = find("github", github)
        if not github_url:
            raise ValueError("GitHub connector required")
        return cls(transport, issue, github_url, find("openrouter", router), env.get("REWIND_MODEL"),
                   env.get("REWIND_OPENROUTER_PATH", DEFAULT_ROUTER_PATH))

    def read_issue(self):
        if self.transport(self.github)["number"] != int(self.issue.split("/")[-1]):
            raise ValueError("Wrong issue")

    def publish(self, record):
        body = PREFIX + json.dumps(record, sort_keys=True)
        result = self.transport(self.github + "/comments", {"body": body})
        if result.get("body") != body or not result.get("id"):
            raise RuntimeError("Unconfirmed journal write")

    def recall(self, run, attempt):
        # A public comment can only describe an existing, bounded patch.
        for page in range(1, 11):
            suffix = "" if isinstance(self.transport, MockGateway) else f"?per_page=100&page={page}"
            comments = self.transport(self.github + "/comments" + suffix)
            for comment in reversed(comments):
                body = comment.get("body") or ""
                if not body.startswith(PREFIX):
                    continue
                try:
                    entry = json.loads(body[len(PREFIX):])
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("run") == run and entry.get("attempt") == attempt:
                    return entry
            if len(comments) < 100 or not suffix:
                return None
        raise RuntimeError("Issue too large")

    def suggest(self, lesson):
        prompt = ("Choose exactly one strategy for converting ISO deadlines to UTC. "
                  "Reply fixed for adding 9 hours, offset for astimezone, "
                  "or subtract for subtracting utcoffset. " + lesson)
        result = self.transport(self.router + self.router_path, {
            "model": self.model, "max_tokens": 64,
            "messages": [{"role": "user", "content": prompt}]})
        return result["choices"][0]["message"]["content"].strip().lower()



class LocalSnapshots:
    label = "LOCAL-SIM"

    def __init__(self, root):
        self.workspace = root / "workspace"
        self.staging = root / "restored"
        self.old = root / "failed"
        self.snapshots = root / "snapshots"
        self.snapshots.mkdir(exist_ok=True)

    def recover(self):
        # The old workspace moves only after the staged copy is complete.
        for path in (self.workspace, self.staging, self.old):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError("Invalid workspace directory")
        if not self.workspace.exists():
            for sibling in (self.staging, self.old):
                if sibling.exists():
                    sibling.rename(self.workspace)
                    break
        for sibling in (self.staging, self.old):
            if sibling.exists():
                shutil.rmtree(sibling)

    def create(self, marker):
        checkpoint = "local-" + marker
        shutil.copytree(self.workspace, self.snapshots / checkpoint)
        return checkpoint

    def restore(self, checkpoint, marker):
        if checkpoint != "local-" + marker or not re.fullmatch(r"local-[a-f0-9]{32}", checkpoint):
            raise ValueError("Foreign snapshot")
        snapshot = self.snapshots / checkpoint
        saved = load(snapshot / "state.json", {})
        if saved.get("phase") != "PLANNED" or saved.get("marker") != marker:
            raise ValueError("Invalid snapshot")
        self.recover()
        shutil.copytree(snapshot, self.staging)
        self.workspace.rename(self.old)
        try:
            self.staging.rename(self.workspace)
        except OSError:
            self.old.rename(self.workspace)
            raise
        shutil.rmtree(self.old)
        return True


class SpriteSnapshots:
    label = "SPRITE"

    def command(self, *args):
        return subprocess.check_output(
            ["sprite-env", "checkpoints", *args], text=True, stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT, timeout=90)

    def create(self, marker):
        output = self.command("create", "--comment", "rewind-" + marker)
        ids = set(re.findall(r"\bv[0-9]+\b", output))
        if len(ids) != 1:
            raise ValueError("Ambiguous checkpoint")
        return ids.pop()

    def restore(self, checkpoint, marker):
        if not re.fullmatch(r"v[0-9]+", checkpoint):
            raise ValueError("Invalid checkpoint")
        listing = self.command("list")
        if not any(re.search(rf"\b{checkpoint}\b", line) and "rewind-" + marker in line
                   for line in listing.splitlines()):
            raise ValueError("Missing checkpoint")
        self.command("restore", checkpoint)
        # The supervisor will start a fresh process on the restored disk.
        return False


def run_tests(repo):
    result = subprocess.run(
        [sys.executable, "-E", "-s", "-B", "-m", "unittest", "-v", "test_deadline"],
        cwd=repo, capture_output=True, text=True, timeout=15)
    # Keep the test names, outcomes and assertion values, omitting filesystem paths.
    lines = []
    for line in result.stderr.splitlines():
        if line.startswith("test_") and " ... " in line:
            name, outcome = line.rsplit(" ... ", 1)
            lines.append(name.split()[0] + " ... " + outcome)
        elif line.startswith(("AssertionError:", "FAILED", "OK")):
            lines.append(line)
    if not lines or not lines[-1].startswith(("OK", "FAILED")):
        raise RuntimeError("Incomplete test output")
    return result.returncode == 0, "\n".join(lines)


def validate_journal(entry, current, marker):
    for key in ("attempt", "strategy", "checkpoint", "diff", "source"):
        if entry.get(key) != current[key]:
            raise ValueError("Unexpected journal")
    if entry.get("marker") != marker or entry.get("lesson") != LESSON:
        raise ValueError("Unexpected lesson")
    if not re.fullmatch(r"[a-zA-Z0-9_ .:()=!\n'+-]{1,1500}", entry.get("output", "")):
        raise ValueError("Invalid output")
    for line in entry["output"].splitlines():
        if not re.fullmatch(
            r"test_(?:utc_stays_put|western_deadline_crosses_midnight|half_hour_offset|missing_offset) \.\.\. (?:ok|FAIL|ERROR)"
            r"|AssertionError: '[0-9T:+-]+' != '[0-9T:+-]+'|FAILED \((?:failures|errors)=[0-9]+\)", line):
            raise ValueError("Unexpected test output")
    if not entry["output"].splitlines()[-1].startswith("FAILED"):
        raise ValueError("Invalid test result")
    return {**current, "output": entry["output"], "lesson": LESSON, "passed": False, "restored": True}


class Agent:
    def __init__(self, root, gateway, snapshots, cooldown=120, runs_per_day=12, public_model=False):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.gateway = gateway
        self.snapshots = snapshots
        self.cooldown = max(900, cooldown) if self.mode == "LIVE" else cooldown
        self.runs_per_day = runs_per_day
        self.public_model = public_model
        self.workspace = root / "workspace"
        self.lock = (root / "run.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another worker owns the workspace, including any restore in progress.
            pass
        else:
            try:
                if isinstance(snapshots, LocalSnapshots):
                    snapshots.recover()
                self.workspace.mkdir(exist_ok=True)
            finally:
                fcntl.flock(self.lock, fcntl.LOCK_UN)
        self.repo = self.workspace / "repo"
        self.path = self.workspace / "state.json"
        self.guard = threading.Lock()
        self.busy = False
        self.state = load(self.path, {"phase": "IDLE", "attempts": [], "calls": 0, "until": 0})
        if self.state.get("mode", self.mode) != self.mode or self.state.get("adapter", snapshots.label) != snapshots.label:
            raise ValueError("Use a separate data directory for each mode")

    def transition(self, phase, **changes):
        self.state.update(changes, phase=phase)
        save(self.path, self.state)
        logging.info("%s %s", self.mode, phase)

    @property
    def mode(self):
        return "MOCK" if isinstance(self.gateway.transport, MockGateway) else "LIVE"

    def budget(self, now):
        day = int(now // DAY_SECONDS)
        runs = self.state.get("runs_today", 0) if self.state.get("run_day") == day else 0
        until = self.state["until"]
        if runs >= self.runs_per_day:
            until = max(until, (day + 1) * DAY_SECONDS)
        return day, runs, until

    def status(self):
        state = self.state
        now = time.time()
        _, _, until = self.budget(now)
        names = re.compile(r"token|secret|password|credential|api_?key|private_?key", re.I)
        return {
            "phase": state["phase"], "attempts": state["attempts"] or state.get("replay", []),
            "calls": state["calls"],
            "busy": self.busy, "cooldown": max(0, math.ceil(until - now)),
            "gateway": self.mode, "checkpoints": self.snapshots.label,
            "model": "OpenRouter" if self.public_model and self.gateway.router else "Built-in",
            "key_matches": sum(bool(names.search(name)) for name in os.environ),
            "issue": self.gateway.issue.rsplit("/", 1)[-1],
        }

    def start(self, resume=False):
        with self.guard:
            if self.busy:
                return 409
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 409
            self.state = load(self.path, self.state)
            phase = self.state["phase"]
            if resume and (phase in ("DONE", "ERROR") or "run" not in self.state):
                self.release()
                return 200
            if not resume:
                now = time.time()
                day, runs, until = self.budget(now)
                if phase not in ("IDLE", "DONE", "ERROR") or now < until:
                    self.release()
                    return 429
                self.transition("IDLE", run=uuid4().hex, calls=0, until=now + self.cooldown,
                                run_day=day, runs_today=runs + 1,
                                mode=self.mode, adapter=self.snapshots.label,
                                replay=self.state["attempts"], attempts=[])
            self.busy = True
            threading.Thread(target=self.work, daemon=True).start()
            return 202

    def release(self):
        self.busy = False
        fcntl.flock(self.lock, fcntl.LOCK_UN)

    def work(self):
        try:
            self.advance()
        except Exception as error:
            logging.error("%s run stopped (%s)", self.mode, type(error).__name__)
            self.transition("ERROR")
        finally:
            with self.guard:
                self.release()

    def plan(self):
        state = self.state
        attempts = state["attempts"]
        lesson = attempts[-1]["lesson"] if attempts else ""
        used = {item["strategy"] for item in attempts}
        if not lesson:
            choice = "fixed"
        elif "UTC offset" in lesson and "offset" not in used:
            choice = "offset"
        else:
            choice = "subtract"
        source = "Built-in"
        if (self.public_model and self.gateway.router and state["calls"] < MAX_CALLS
                and state["calls"] == len(attempts)):
            self.transition(state["phase"], calls=state["calls"] + 1)
            suggestion = self.gateway.suggest(lesson)
            if suggestion == choice:
                choice = suggestion
                source = "OpenRouter"
        if choice in used or len(attempts) >= MAX_ATTEMPTS:
            raise ValueError("No fresh strategy")
        marker = uuid4().hex
        current = {"attempt": len(attempts) + 1, "strategy": choice, "source": source,
                   "title": STRATEGIES[choice][0], "checkpoint": "", "diff": "",
                   "output": "", "lesson": "", "restored": False, "passed": None}
        self.transition("PLANNED", attempts=attempts + [current], marker=marker)

    def advance(self):
        if not self.busy:
            raise RuntimeError("Run lock required")
        if self.state["phase"] == "IDLE":
            self.gateway.read_issue()
            self.repo.mkdir(exist_ok=True)
            for filename in ("deadline.py", "test_deadline.py"):
                shutil.copyfile(SEED / filename, self.repo / filename)
        while True:
            state = self.state
            phase = state["phase"]
            if phase in ("IDLE", "RETRY"):
                self.plan()
                continue
            current = state["attempts"][-1]
            if phase == "PLANNED":
                entry = self.gateway.recall(state["run"], current["attempt"])
                if entry:
                    # A restored checkpoint predates the edit and the journal write.
                    if (self.repo / "deadline.py").read_bytes() != (SEED / "deadline.py").read_bytes():
                        raise ValueError("Workspace was not rewound")
                    checkpoint = entry["checkpoint"]
                    if self.snapshots.label == "LOCAL-SIM":
                        if checkpoint != "local-" + state["marker"]:
                            raise ValueError("Unexpected snapshot")
                    elif not re.fullmatch(r"v[0-9]+", checkpoint):
                        raise ValueError("Unexpected checkpoint")
                    restored = {**current, "checkpoint": checkpoint, "diff": patch(current["strategy"])[1]}
                    current.update(validate_journal(entry, restored, state["marker"]))
                    self.transition("RETRY" if current["attempt"] < MAX_ATTEMPTS else "DONE")
                    continue
                current["checkpoint"] = self.snapshots.create(state["marker"])
                self.transition("CHECKPOINTED")
            elif phase == "CHECKPOINTED":
                edited, current["diff"] = patch(current["strategy"])
                (self.repo / "deadline.py").write_text(edited)
                self.transition("APPLIED")
            elif phase == "APPLIED":
                current["passed"], current["output"] = run_tests(self.repo)
                self.transition("TESTED")
            elif phase == "TESTED":
                if current["passed"]:
                    self.transition("DONE")
                    return
                current["lesson"] = LESSON
                entry = self.gateway.recall(state["run"], current["attempt"])
                if entry is None:
                    self.gateway.publish({**current, "run": state["run"], "marker": state["marker"]})
                else:
                    validate_journal(entry, current, state["marker"])
                self.transition("JOURNALED")
            elif phase == "JOURNALED" or (phase == "RESTORING" and isinstance(self.snapshots, LocalSnapshots)):
                # A recovered failed/ workspace can still hold the pre-swap state.
                if phase == "JOURNALED":
                    self.transition("RESTORING")
                persisted = load(self.path, None)
                if persisted != state or not self.busy:
                    raise RuntimeError("Restore requires the active checkpoint and lock")
                if not self.snapshots.restore(current["checkpoint"], state["marker"]):
                    return
                self.state = load(self.path, None)
            elif phase == "DONE":
                return
            else:
                raise RuntimeError("Interrupted restore")



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Keep request paths, headers and client addresses out of logs.
        pass

    def respond(self, code, data, kind="application/json"):
        if kind == "application/json":
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self.respond(200, self.server.page, "text/html")
        elif self.path == "/healthz":
            status = self.server.agent.status()
            self.respond(200, {"status": "ok", "phase": status["phase"],
                               "gateway": status["gateway"], "checkpoints": status["checkpoints"]})
        elif self.path == "/status":
            self.respond(200, self.server.agent.status())
        else:
            self.respond(404, {"error": "Unknown route"})

    def do_POST(self):
        if self.path != "/run":
            self.respond(404, {"error": "Unknown route"})
            return
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self.respond(400, {"error": "Expected an empty request"})
            return
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            self.respond(403, {"error": "Use the demo page"})
            return
        code = self.server.agent.start()
        self.respond(code, self.server.agent.status())


def make_agent(env):
    root = Path(env.get("REWIND_DATA", APP / ".rewind")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    mode = env.get("REWIND_MODE", "mock")
    if mode == "mock":
        gateway = Gateway(MockGateway(root / "comments.json"), MOCK_ISSUE, "mock://gateway/github")
        snapshots = LocalSnapshots(root)
    elif mode == "live":
        gateway = Gateway.discover(env)
        snapshots = SpriteSnapshots() if shutil.which("sprite-env") else LocalSnapshots(root)
    else:
        raise ValueError("Invalid mode")
    cooldown = int(env.get("REWIND_COOLDOWN", "120"))
    if cooldown < 0:
        raise ValueError("Invalid cooldown")
    runs_per_day = int(env.get("REWIND_RUNS_PER_DAY", "12"))
    if runs_per_day < 1:
        raise ValueError("Invalid daily run limit")
    return Agent(root, gateway, snapshots, cooldown, runs_per_day, env.get("REWIND_PUBLIC_MODEL") == "1")


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        agent = make_agent(os.environ)
        port = int(os.environ.get("PORT", 8080))
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        server.agent = agent
        server.page = (APP / "index.html").read_bytes()
        logging.info("%s %s listening on port %d", agent.mode, agent.snapshots.label, port)
        agent.start(resume=True)
        with server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as error:
        logging.error("Startup failed (%s)", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

