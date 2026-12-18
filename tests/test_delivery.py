import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.examples import example_store
from agent.model import ChatModel, ModelConfig, ModelError
from agent.storage import Store


ROOT = Path(__file__).resolve().parents[1]


class DeliveryTests(unittest.TestCase):
    def test_model_config_provider_selection_and_repr(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            env = Path(tmp) / ".env"
            env.write_text("ANTHROPIC_API_KEY=unrelated\nSILICONFLOW_API_KEY=synthetic-only-credential\n", encoding="utf-8")
            config = ModelConfig.load(env)
            self.assertEqual(config.provider, "siliconflow")
            self.assertNotIn(config.key, repr(config))
            env.write_text("DeepSeek_API_KEY=\"synthetic-direct-credential\" # local\n"
                           "DeepSeek_BASE_URL=https://api.deepseek.com/v1\n", encoding="utf-8")
            direct = ModelConfig.load(env)
            self.assertEqual(direct.provider, "deepseek")
            self.assertEqual(direct.key, "synthetic-direct-credential")
            self.assertEqual(direct.endpoint, "https://api.deepseek.com/v1/chat/completions")
            env.write_text("ANTHROPIC_API_KEY=unrelated\n", encoding="utf-8")
            with self.assertRaises(ModelError):
                ModelConfig.load(env)

    def test_adapter_sends_one_json_request(self):
        config = ModelConfig("deepseek", "synthetic-model", "https://api.deepseek.com/chat/completions", "synthetic")
        with patch("agent.model.build_opener") as mocked:
            response = mocked.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"choices":[{"message":{"content":"reply"}}]}'
            self.assertEqual(asyncio.run(ChatModel(config).complete([{"role": "user", "content": "hello"}])), "reply")
            request = mocked.return_value.open.call_args.args[0]
            self.assertEqual(json.loads(request.data)["response_format"], {"type": "json_object"})
            self.assertEqual(mocked.return_value.open.call_count, 1)

    @unittest.skipUnless(shutil.which("git"), "Git required for ignore-rule validation")
    def test_rel03_git_ignores_secrets_and_keeps_public_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            shutil.copyfile(ROOT / ".gitignore", directory / ".gitignore")
            shutil.copyfile(ROOT / ".env.example", directory / ".env.example")
            for filename in (".env", ".env.local", "people.sqlite3", "people.sqlite3-wal", "trace.log"):
                (directory / filename).write_text("synthetic marker", encoding="utf-8")
            subprocess.run(["git", "init", "--quiet"], cwd=directory, check=True, capture_output=True)
            status = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard"], cwd=directory, text=True)
            self.assertEqual(set(status.splitlines()), {".env.example", ".gitignore"})

    def test_rel01_clean_directory_cli_without_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp)
            shutil.copytree(ROOT / "agent", clean / "agent", ignore=shutil.ignore_patterns("__pycache__"))

            command = [sys.executable, "-X", "utf8", "-m", "agent"]
            caller = clean
            if os.name == "nt":
                launcher = clean / "minimal-agent.cmd"
                shutil.copyfile(ROOT / launcher.name, launcher)
                command = [str(launcher)]
                caller = clean / "other-directory"
                caller.mkdir()

            def cli(*args):
                return subprocess.check_output([*command, *args], cwd=caller, encoding="utf-8")

            session = cli("new", "独立会话").strip()
            self.assertIn(session, cli("list"))
            self.assertIn("独立会话", cli("list"))
            self.assertEqual(cli("history", session), "")

    def test_existing_demo_database_keeps_todos_and_reminder_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            old = Store(path)
            session = old.new_session("local", "legacy")
            with old.connect(True) as db:
                db.execute("ALTER TABLE sessions ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE sessions SET stale=2 WHERE id=?", (session,))
                db.execute("CREATE TABLE todos (id TEXT PRIMARY KEY, session_id TEXT, title TEXT, status TEXT)")
                db.execute("INSERT INTO todos VALUES ('old-note', ?, '旧待办', 'open')", (session,))
            reopened = example_store(path)
            with reopened.connect() as db:
                self.assertEqual(db.execute("SELECT stale FROM sessions WHERE id=?", (session,)).fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT title FROM todos WHERE session_id=?", (session,)).fetchone()[0], "旧待办")


WORKER = """
import asyncio, json, sys
from pathlib import Path
from agent.runtime import Runtime
from agent.storage import Store
from agent.tools import Registry
from tests.helpers import final
db, session, name, markers = sys.argv[1:]
class Fake:
    async def complete(self, messages):
        active = Path(markers)
        (active / name).touch()
        if name == 'first':
            while not (active / 'release').exists():
                await asyncio.sleep(.03)
        else:
            assert 'first reply' in str(json.loads(messages[-1]['content'])['recent'])
        return final(name+' reply')
reply = asyncio.run(Runtime(Store(db), Fake(), Registry()).run('A', session, name))
print(reply.text)
"""


class ProcessQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_ses08_independent_processes_serialize_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.sqlite3"
            store = Store(path)
            session = store.new_session("A", "queue")

            async def worker(name):
                return await asyncio.create_subprocess_exec(sys.executable, "-X", "utf8", "-c", WORKER,
                    str(path), session, name, tmp, cwd=ROOT, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)

            async def wait_for(test):
                async with asyncio.timeout(8):
                    while not test():
                        await asyncio.sleep(0.04)

            def queued():
                with store.connect() as db:
                    return bool(db.execute("SELECT 1 FROM turns WHERE status='queued'").fetchone())

            first, second = await worker("first"), None
            try:
                await wait_for(lambda: (Path(tmp) / "first").is_file())
                second = await worker("second")
                await wait_for(queued)
                self.assertFalse((Path(tmp) / "second").exists())
                (Path(tmp) / "release").touch()
                first_output, first_error = await asyncio.wait_for(first.communicate(), 8)
                second_output, second_error = await asyncio.wait_for(second.communicate(), 8)
                self.assertEqual(first.returncode, 0, first_error.decode())
                self.assertEqual(second.returncode, 0, second_error.decode())
                self.assertIn(b"first reply", first_output)
                self.assertIn(b"second reply", second_output)
            finally:
                for process in (first, second):
                    if process is not None and process.returncode is None:
                        process.kill()
                        await process.wait()
