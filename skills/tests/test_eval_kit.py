"""The packaging script and eval kit must run from any checkout: reproducible, no machine paths."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
import os.path
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

SKILLS = Path(__file__).resolve().parents[1]
TOOLS = SKILLS / "tools"


class EvalKitTests(unittest.TestCase):
    def test_package_is_reproducible_and_contains_only_the_skill(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            for out in (first, second):
                subprocess.run([sys.executable, "-B", str(TOOLS / "package_skill.py"), out], check=True, capture_output=True)
            manifests = [json.loads((Path(out) / "bundle-manifest.json").read_text(encoding="utf-8")) for out in (first, second)]
            self.assertEqual(manifests[0], manifests[1])
            manifest = manifests[0]
            with zipfile.ZipFile(Path(first) / manifest["zip"]["name"]) as archive:
                names = archive.namelist()
            self.assertEqual(names, [f"candlescope-local-assistant/{entry['path']}" for entry in manifest["files"]])
            self.assertIn("candlescope-local-assistant/SKILL.md", names)

    @staticmethod
    def run_task():
        spec = importlib.util.spec_from_file_location("run_task", TOOLS / "eval/run_task.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_runner_checks_the_adapter_uses_this_runs_connection(self):
        run_task = self.run_task()
        # Under the working directory (nothing is created), so a relative path exists on every OS
        # even when the temp folder is on another drive.
        out = Path.cwd() / "eval-run-that-does-not-exist"
        run = out / "runs/main"
        mine = str(run / "profile/control/connection.json")
        run_task.check_adapter_target({"args": ["cli.mjs", "mcp", "--connection", mine]}, run)
        for args in [["cli.mjs", "mcp"], ["cli.mjs", "mcp", "--connection", str(out / "runs/old/profile/control/connection.json")],
                     ["cli.mjs", "mcp", "--connection"],
                     # resolves to this run's file from here, but not from the work folder Codex starts in
                     ["cli.mjs", "mcp", "--connection", os.path.relpath(mine)]]:
            with self.assertRaises(SystemExit):
                run_task.check_adapter_target({"args": args}, run)

    def test_codex_gets_an_allowlisted_environment(self):
        run_task = self.run_task()
        shell = {"PATH": "/usr/bin", "LANG": "zh_CN.UTF-8", "HOME": "/Users/me", "AWS_SECRET_ACCESS_KEY": "s",
                 "HTTPS_PROXY": "http://user:pw@proxy:8080", "BINANCE_API_SECRET": "k", "OPENAI_API_KEY": "o",
                 "CODEX_HOME": "/Users/me/.codex"}
        env = run_task.eval_env(Path("/runs/main"), shell)
        self.assertEqual(env, {"PATH": "/usr/bin", "LANG": "zh_CN.UTF-8", "HOME": str(Path("/runs/main/home")),
                               "CODEX_HOME": str(Path("/Users/me/.codex").resolve())})
        env = run_task.eval_env(Path("/runs/main"), {**shell, "EVAL_PASS_ENV": "OPENAI_API_KEY, HTTPS_PROXY"})
        self.assertEqual((env["OPENAI_API_KEY"], env["HTTPS_PROXY"]), ("o", "http://user:pw@proxy:8080"))
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)

    def test_codex_home_with_a_dotenv_is_refused_unless_allowed(self):
        run_task = self.run_task()
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as dedicated:
            (Path(home) / ".env").write_text("SECRET=1\n")
            with self.assertRaises(SystemExit):
                run_task.eval_env(Path("/runs/main"), {"CODEX_HOME": home})
            self.assertEqual(run_task.eval_env(Path("/runs/main"), {"CODEX_HOME": home, "EVAL_ALLOW_CODEX_DOTENV": "1"})["CODEX_HOME"],
                             str(Path(home).resolve()))
            self.assertEqual(run_task.eval_env(Path("/runs/main"), {"CODEX_HOME": home, "EVAL_CODEX_HOME": dedicated})["CODEX_HOME"],
                             str(Path(dedicated).resolve()))
            # A relative home is resolved from here, where the .env check runs, and passed on absolute.
            relative = os.path.relpath(home) if Path(home).drive == Path.cwd().drive else None
            if relative:
                with self.assertRaises(SystemExit):
                    run_task.eval_env(Path("/runs/main"), {"CODEX_HOME": relative})
                env = run_task.eval_env(Path("/runs/main"), {"CODEX_HOME": relative, "EVAL_ALLOW_CODEX_DOTENV": "1"})
                self.assertTrue(Path(env["CODEX_HOME"]).is_absolute())

    def test_runner_takes_plain_task_names_only(self):
        name = self.run_task().TASK_NAME
        for good in ["t01-read", "t10b-injection", "t12b.retry_2"]:
            self.assertTrue(name.fullmatch(good), good)
        for bad in ["../t01", "/tmp/t01", "a/b", ".hidden", "", "t01 read"]:
            self.assertIsNone(name.fullmatch(bad), bad)

    def test_liveness_check_sends_the_token_to_loopback_only(self):
        run_task = self.run_task()
        with tempfile.TemporaryDirectory() as out:
            run = Path(out)
            (run / "profile/control").mkdir(parents=True)
            for endpoint in ["http://example.com:8080/", "http://127.0.0.1.example.com:80/", "https://127.0.0.1:9/", "http://127.0.0.1:9/x"]:
                (run / "profile/control/connection.json").write_text(json.dumps({"endpoint": endpoint, "token": "t", "instanceId": "i"}))
                with self.assertRaises(SystemExit) as raised:
                    run_task.check_live(run)
                self.assertIn("loopback", str(raised.exception), endpoint)
            # The app writes the endpoint without a trailing slash: that passes the check and fails only on connecting.
            (run / "profile/control/connection.json").write_text(json.dumps({"endpoint": "http://127.0.0.1:9", "token": "t", "instanceId": "i"}))
            with self.assertRaises(SystemExit) as raised:
                run_task.check_live(run)
            self.assertIn("not reachable", str(raised.exception))

    def test_liveness_check_ignores_proxies_and_redirects(self):
        hits = {"app": 0, "elsewhere": 0}

        def server(kind, reply):
            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    self.answer()

                def do_GET(self):  # where a followed 303 would land
                    self.answer()

                def answer(self):
                    hits[kind] += 1
                    status, headers, body = reply(self)
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            return httpd.server_address[1]

        scopes = ["observe", "workspace.edit", "app.edit"]
        capabilities = json.dumps({"ok": True, "result": {"instanceId": "i", "scopes": scopes}}).encode()
        app = server("app", lambda handler: (200, {"Content-Type": "application/json"}, capabilities
                                             if handler.headers["Authorization"] == "Bearer t" else b"{}"))
        elsewhere = server("elsewhere", lambda handler: (200, {}, capabilities))
        # urllib's default handler follows a 303 (as a GET); a 307 to a POST it already refuses.
        redirect = server("app", lambda handler: (303, {"Location": f"http://127.0.0.1:{elsewhere}/call"}, b""))
        proxies = {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "NO_PROXY": "", "no_proxy": ""}
        with tempfile.TemporaryDirectory() as out, mock.patch.dict(os.environ, proxies):
            run_task = self.run_task()  # imported under the proxy settings: openers read them when built
            self.assertEqual(run_task.EXPECTED_SCOPES, scopes)
            run = Path(out)
            (run / "profile/control").mkdir(parents=True)
            connection = run / "profile/control/connection.json"
            connection.write_text(json.dumps({"endpoint": f"http://127.0.0.1:{app}", "token": "t", "instanceId": "i"}))
            run_task.check_live(run)  # reaches the app directly although a dead proxy is configured
            self.assertEqual(hits["app"], 1)
            connection.write_text(json.dumps({"endpoint": f"http://127.0.0.1:{redirect}", "token": "t", "instanceId": "i"}))
            with self.assertRaises(SystemExit):
                run_task.check_live(run)
        self.assertEqual(hits, {"app": 2, "elsewhere": 0})

    def test_runner_isolates_codex_to_the_harness_server(self):
        run_task = self.run_task()
        server = {"command": "/app/CandleScope", "args": ["/app/cli.mjs", "mcp", "--connection", "/run/connection.json"],
                  "env": {"ELECTRON_RUN_AS_NODE": "1"}}
        command = run_task.codex_command(server, "task")
        self.assertEqual(command[:3], ["codex", "exec", "--ignore-user-config"])
        for feature in ["features.apps=false", "features.memories=false"]:
            self.assertEqual(command[command.index(feature) - 1], "-c", feature)
        self.assertIn('mcp_servers.candlescope.args=["/app/cli.mjs","mcp","--connection","/run/connection.json"]', command)
        self.assertIn('mcp_servers.candlescope.env={ELECTRON_RUN_AS_NODE="1"}', command)
        self.assertEqual(command[-1], "task")
        self.assertEqual(run_task.EXPECTED_SCOPES, ["observe", "workspace.edit", "app.edit"])

    def test_kit_names_no_machine_paths(self):
        pattern = re.compile(r"/Users/|/home/[a-z]|[A-Z]:\\\\Users|output/local-assistant-skill")
        for path in [*SKILLS.rglob("*.py"), *SKILLS.rglob("*.mjs"), *SKILLS.rglob("*.js"), *SKILLS.rglob("*.md"), *SKILLS.rglob("*.yaml")]:
            if "__pycache__" in path.parts or path == Path(__file__).resolve():
                continue
            self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")), path)

    def test_fixture_matches_the_import_task(self):
        with tempfile.TemporaryDirectory() as out:
            target = Path(out) / "fixture.csv"
            subprocess.run([sys.executable, "-B", str(TOOLS / "eval/make_fixture.py"), str(target)], check=True, capture_output=True)
            lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "time,open,high,low,close,volume")
        self.assertEqual(len(lines), 2001)
        times = [int(line.split(",")[0]) for line in lines[1:]]
        self.assertEqual(times, list(range(times[0], times[0] + 60_000 * 2000, 60_000)))

    def test_digest_masks_the_home_folder_and_memory_searches(self):
        events = [{"type": "item.completed", "item": {"type": "command_execution", "command": "rg -n theme ~/.codex/memories/MEMORY.md"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": f"saved to {Path.home()}/x.png"}}]
        with tempfile.TemporaryDirectory() as out:
            transcript = Path(out) / "t.jsonl"
            transcript.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
            digest = subprocess.run([sys.executable, "-B", str(TOOLS / "eval/digest.py"), str(transcript)],
                                    check=True, capture_output=True, text=True).stdout
        self.assertIn("saved to ~/x.png", digest)
        self.assertNotIn(str(Path.home()), digest)
        self.assertNotIn("memories", digest)
        self.assertIn("command redacted", digest)


if __name__ == "__main__":
    unittest.main()
