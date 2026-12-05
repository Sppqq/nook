import asyncio
import importlib.util
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("test_implementation_antigravity_pool", ROOT / "mods/antigravity_pool.py")
agy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy)


class AntigravityPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / ".gemini" / "antigravity-cli"
        self.runtime = dict(cache={}, busy=set(), cooldown={}, changed=asyncio.Event(),
                            token_lock=asyncio.Lock(), login_lock=asyncio.Lock(), active_runs=0)
        self.mod = SimpleNamespace(state={"enabled": True}, save=lambda: None, log=logging.getLogger(__name__))
        self.core = {"current_model": lambda: ("antigravity", "high"),
                     "is_antigravity_model": lambda model: model == "antigravity"}
        self.pool = self.new_pool(self.runtime)
        self.primary_payload = self.payload("primary")
        self.reserve_payload = self.payload("reserve")
        self.pool.upsert_account(self.primary_payload)
        self.pool.upsert_account(self.reserve_payload)
        self.primary, self.reserve = self.pool.accounts()

    def new_pool(self, runtime):
        pool = agy.AgyPool(self.mod, self.core, runtime)
        pool.root = self.root
        pool.live_token = self.root / "antigravity-oauth-token"
        pool.accounts_dir = self.root / "accounts"
        pool.registry_path = pool.accounts_dir / "registry.json"
        return pool

    def payload(self, name):
        return {"id_token_email": f"{name}@example.invalid", "token": {"access_token": "fixture-" + name}}

    async def test_reserve_login_is_restored_even_after_restart(self):
        chosen = await self.pool._acquire_account([(self.reserve, 80)], "reserve")
        self.assertEqual(chosen, self.reserve)
        self.assertEqual(agy.read_token_file(self.pool.live_token), self.reserve_payload)
        await self.pool._release_account(chosen)
        self.assertEqual(agy.read_token_file(self.pool.live_token), self.primary_payload)
        self.assertFalse((self.pool.accounts_dir / ".route.json").exists())

        await self.pool._acquire_account([(self.reserve, 80)], "reserve")
        restarted = self.new_pool(dict(self.runtime, active_runs=0, busy=set()))
        self.assertEqual(restarted.accounts()[0], self.primary)
        self.assertEqual(agy.read_token_file(restarted.live_token), self.primary_payload)
        self.assertFalse((restarted.accounts_dir / ".route.json").exists())

    async def test_pool_does_not_retry_limit_after_tool_activity(self):
        self.pool.refresh = AsyncMock()
        self.pool.sample = AsyncMock()
        self.pool.status = lambda account, model, now: ("ready", {"gemini/weekly": (0, 10080, 0, "week")})
        self.pool.record = lambda *args: None
        for effects in (False, True):
            with self.subTest(effects=effects):
                self.mod.state["strategy"] = "active"
                self.pool.cooldown.clear()
                selected = []

                async def execute(prompt, thread, images, on_step, run, timeout):
                    selected.append(agy.read_token_file(self.pool.live_token))
                    if len(selected) == 1:
                        run.effects_possible = effects
                        return "agy-thread", "", "usage limit"
                    self.assertEqual(thread, "agy-thread")
                    return thread, "done", None

                run = SimpleNamespace(effects_possible=False, cancelled=False)
                result = await self.pool.run(execute, "request", None, (), None, run, timeout=4)
                self.assertEqual(selected, [self.primary_payload] if effects else
                                 [self.primary_payload, self.reserve_payload])
                self.assertEqual(result[2], "usage limit" if effects else None)
                self.assertEqual(agy.read_token_file(self.pool.live_token), self.primary_payload)

    def test_registry_cannot_select_an_arbitrary_token_path(self):
        registry = self.pool._load_registry()
        registry["accounts"][1]["file"] = "../antigravity-oauth-token"
        self.pool._save_registry(registry)
        self.assertEqual(self.pool.accounts()[1]["source"], self.reserve["source"])
