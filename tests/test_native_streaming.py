import asyncio
import json
from types import SimpleNamespace
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram.types import Update
from codex_stream import TurnEvents, run_turn
from telegram_stream import Draft, TelegramAPIError, draft_markup, redact
from ui_settings import apply_action


class NativeStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "config.json").write_text(json.dumps({"bot_token": "123456:" + "X" * 35, "owner_id": 42}))
        path = Path(__file__).resolve().parents[1] / "bot.py"
        self.runtime = {"__file__": str(path), "__name__": "disposable_native_nook"}
        with patch.dict(os.environ, {"NOOK_HOME": str(self.root)}):
            exec(compile(path.read_bytes(), str(path), "exec"), self.runtime)
        self.bot = SimpleNamespace(**self.runtime)
        self.addAsyncCleanup(self.bot.bot.session.close)
        self.run = self.bot.Run()
        self.transport = AsyncMock(return_value=True)
        self.draft = Draft(42, self.run, "brief", True, True, self.root,
                           ["secret-for-test"], self.transport, self.bot.rich_payload,
                           lambda draft: {"inline_keyboard": []}, lambda *args: None)
        self.run.stream = self.draft

    async def test_stable_rich_draft_and_private_data(self):
        self.draft.started -= 63
        self.draft.mode = "detailed"
        self.draft.summary(("r", 0), "Continuing safely secret-for-test /home/admin/private password=hidden.", replace=True)
        await self.draft.flush()
        self.draft.answer("First tokens  ", "")
        await self.draft.flush()
        thinking, answering = self.transport.call_args_list
        self.assertEqual(thinking.args, ("sendRichMessageDraft",))
        self.assertEqual(thinking.kwargs["rich_message"]["blocks"][0],
                         {"type": "thinking", "text": "Reviewing your request · 1:03"})
        self.assertNotIn("secret-for-test", str(thinking))
        self.assertNotIn("/home/admin", str(thinking))
        self.assertNotIn("password=hidden", str(thinking))
        self.assertEqual(thinking.kwargs["draft_id"], answering.kwargs["draft_id"])
        self.assertTrue(answering.kwargs["can_stop"])
        self.assertIn("First tokens", answering.kwargs["rich_message"]["markdown"])

    async def test_brief_shows_command_stage_and_detailed_waits_for_complete_summary(self):
        event = TurnEvents(self.run, self.draft)
        self.draft.english = False
        command = {"id": "cmd", "type": "commandExecution", "command": "cat /home/private/secret.py",
                   "commandActions": [{"type": "read", "path": "/home/private/secret.py"}]}
        event.tool(command, False)
        self.assertRegex(self.draft.status(), r"^Чтение файлов · выполняется · 0:\d\d$")
        event.tool({**command, "exitCode": 0}, True)
        self.draft.summary(("r", 0), "**Preparing a short")
        self.assertRegex(self.draft.status(), r"^Чтение файлов · готово · 0:\d\d$")
        self.assertNotIn("/home/private", self.draft.status())
        self.draft.mode = "detailed"
        self.draft.summary(("r", 0), "**Preparing a short")
        self.assertNotIn("Preparing", self.draft.status())
        self.draft.summary(("r", 0), "**Проверка завершена.** Собираю [итоги](https://example.com).", replace=True)
        self.assertIn("Проверка завершена. Собираю итоги.", self.draft.status())
        self.assertNotIn("**", self.draft.status())

    async def test_queue_receipt_replies_to_request_and_clears_on_start(self):
        lane = self.bot.Lane("user")
        await lane.lock.acquire()
        receipt_sent = asyncio.Event()

        async def send_receipt(*args, **kwargs):
            receipt_sent.set()
            return 100

        with patch.dict(self.bot.STATE, owner_id=42, ui_language="ru"), patch.dict(
                self.runtime, send=AsyncMock(side_effect=send_receipt), delete_msgs=AsyncMock(),
                run_agent=AsyncMock(side_effect=RuntimeError("test stops after admission"))):
            task = asyncio.create_task(self.bot.run_task(lane, "request", reply_to=17, show_progress=False))
            await asyncio.wait_for(receipt_sent.wait(), 1)
            self.assertIn("припаркован в очереди", self.runtime["send"].call_args.args[1])
            self.assertEqual(self.runtime["send"].call_args.kwargs["reply_to"], 17)
            self.runtime["run_agent"].assert_not_awaited()
            lane.lock.release()
            with self.assertRaisesRegex(RuntimeError, "test stops after admission"):
                await task
            self.runtime["delete_msgs"].assert_awaited_once_with(42, [100])
            self.runtime["run_agent"].assert_awaited_once()

    def test_multiword_credential_is_hidden_before_and_after_completion(self):
        configured = ("private recovery phrase",)
        self.assertNotIn("private", redact("Here: private rec", configured, live=True))
        self.assertNotIn("words", redact('token="unknown with words"', ()))

    async def test_fallback_only_for_unsupported_api(self):
        self.transport.side_effect = [
            TelegramAPIError(429, "Too Many Requests", 5),
            TelegramAPIError(404, "Unsupported"),
            TelegramAPIError(404, "Unsupported"),
            {"message_id": 100}, True,
        ]
        with self.assertRaises(TelegramAPIError) as error:
            await self.draft.flush()
        self.assertEqual(error.exception.retry_after, 5)
        self.assertEqual(self.draft.kind, "rich")
        for _ in range(3):
            await self.draft.flush()
        self.assertEqual(self.draft.msg_id, 100)
        self.draft.last = None
        await self.draft.flush()
        self.assertEqual([call.args[0] for call in self.transport.call_args_list], [
            "sendRichMessageDraft", "sendRichMessageDraft", "sendMessageDraft", "sendMessage", "editMessageText",
        ])
        self.assertEqual(self.transport.call_args.kwargs["message_id"], 100)

    async def test_native_stop_owner_current_draft_only(self):
        draft = self.draft
        with patch.dict(self.bot.STATE, owner_id=42), patch.dict(self.bot.ACTIVE_DRAFTS, {draft.identifier: draft}):
            for chat, identifier, topic in ((41, draft.identifier, None), (42, draft.identifier + 1, None),
                                            (42, draft.identifier, 17)):
                self.assertFalse(self.bot.stop_draft(chat, identifier, topic))
            update = Update.model_validate({
                "update_id": 1,
                "stopped_message_generation": {"chat": {"id": 42, "type": "private"},
                                               "draft_id": draft.identifier},
            })
            self.assertIn(update.event_type, self.bot.dp.resolve_used_update_types())
            await self.bot.native_generation_stopped(update.event)
            self.assertTrue(self.run.cancelled)
            self.assertFalse(self.bot.stop_draft(42, draft.identifier))

    async def test_event_projection_uses_only_summary_and_structured_progress(self):
        event = TurnEvents(self.run, self.draft)
        event.thread, event.submitted = "t1", True
        event.acknowledge("r1")

        def notify(name, **params):
            event.notify(name, {"threadId": "t1", "turnId": "r1", **params})

        notify("item/reasoning/textDelta", delta="never-show-raw")
        notify("item/reasoning/summaryTextDelta", itemId="reasoning", summaryIndex=0, delta="Summary text ")
        notify("item/started", item={"id": "test", "type": "commandExecution",
                                     "command": "pytest /home/private/secret.py"})
        notify("item/completed", item={"id": "test", "type": "commandExecution", "exitCode": 1,
                                       "command": "pytest /home/private/secret.py"})
        notify("item/completed", item={"id": "collab", "type": "collabAgentToolCall",
                                       "agentsStates": {"internal-thread-id": {"status": "completed"}}})
        notify("item/started", item={"id": "preamble", "type": "agentMessage", "phase": "commentary"})
        notify("item/agentMessage/delta", itemId="preamble", delta="Working on that.")
        self.assertEqual(self.draft.body, "")
        self.assertEqual(self.draft.partial, "Working on that.")
        notify("item/completed", item={"id": "preamble", "type": "agentMessage", "phase": "commentary",
                                       "text": "Checking the results. /home/private secret-for-test"})
        self.assertIn("Checking the results.", self.draft.status())
        self.assertNotIn("private", self.draft.status())
        notify("item/started", item={"id": "response", "type": "agentMessage", "phase": "final_answer"})
        notify("item/agentMessage/delta", itemId="response", delta="A partial ")
        self.assertEqual(self.draft.body, "A partial ")
        self.assertTrue(self.run.effects_possible)
        rendered = " ".join(full for full, _ in self.draft.steps.values()) + self.draft.status()
        self.assertIn("Check · failed", rendered)
        self.assertIn("done 1", rendered)
        self.assertNotIn("private", rendered)
        self.assertNotIn("never-show-raw", rendered)
        self.assertNotIn("internal-thread-id", rendered)

    async def test_resumed_turn_ignores_replayed_completion(self):
        event = TurnEvents(self.run, self.draft)
        event.thread, event.submitted = "thread-1", True

        def complete(turn_id, answer):
            event.notify("turn/completed", {
                "threadId": "thread-1",
                "turn": {"id": turn_id, "status": "completed", "items": [
                    {"type": "agentMessage", "id": turn_id, "phase": "final_answer", "text": answer},
                ]},
            })

        complete("previous", "Previous answer.")
        event.notify("item/agentMessage/delta", {
            "threadId": "thread-1", "turnId": "current", "itemId": "reply", "delta": "Current draft.",
        })
        self.assertFalse(event.done.done())
        event.acknowledge("current")
        self.assertEqual(self.draft.body, "Current draft.")
        self.assertFalse(event.done.done())
        complete("previous", "Previous answer.")
        self.assertFalse(event.done.done())
        complete("current", "Current answer.")
        self.assertEqual(event.done.result()["id"], "current")
        self.assertEqual(event.answer(), "Current answer.")

    async def test_checkpoint_recovery_reuses_permanent_placeholder(self):
        self.draft.msg_id = 100
        self.draft.answer("Partial answer ", "Partial answer ")
        self.draft.set_main = True
        self.draft.thread = "thread-1"
        self.draft.previous_thread = "old-thread"
        self.draft.save()
        with patch.dict(self.runtime, NATIVE_CHECKPOINTS=self.root, save_state=lambda: None,
                            native_classic=AsyncMock(), native_send=AsyncMock(),
                            remember_msg=lambda *args: None, sent_put=lambda *args: None):
            with patch.dict(self.bot.STATE, owner_id=42, main_thread="old-thread"):
                await self.bot.recover_native_drafts()
                self.assertEqual(self.bot.STATE["main_thread"], "thread-1")
                self.runtime["native_classic"].assert_awaited_once()
                self.runtime["native_send"].assert_not_awaited()
        self.assertFalse(list(self.root.glob("*.json")))

    async def test_interruption_round_trip_keeps_partial_text(self):
        server = self.root / "simulated_server.py"
        server.write_text(
            "import json, sys\n"
            "def send(payload): print(json.dumps(payload), flush=True)\n"
            "for line in sys.stdin:\n"
            " request = json.loads(line); method = request['method']; rid = request.get('id')\n"
            " if method == 'initialize': send({'id': rid, 'result': {}})\n"
            " if method == 'thread/start': send({'id': rid, 'result': {'thread': {'id': 'thread-1'}}})\n"
            " if method == 'turn/start':\n"
            "  send({'id': rid, 'result': {'turn': {'id': 'turn-1'}}})\n"
            "  send({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thread-1', "
            "'turnId': 'turn-1', 'itemId': 'i1', 'delta': 'Partial output.'}})\n"
            " if method == 'turn/interrupt':\n"
            "  assert request['params'] == {'threadId': 'thread-1', 'turnId': 'turn-1'}\n"
            "  send({'id': rid, 'result': {}})\n"
            "  send({'method': 'turn/completed', 'params': {'threadId': 'thread-1', "
            "'turn': {'id': 'turn-1', 'status': 'interrupted'}}})\n")
        task = asyncio.create_task(run_turn(
            [sys.executable, str(server)], str(self.root), os.environ.copy(), "prompt", None, (),
            None, None, self.run, 5, lambda identifier: None, lambda status, error: status))
        async with asyncio.timeout(2):
            while not self.draft.body:
                await asyncio.sleep(.01)
        self.run.cancel()
        self.assertEqual(await task, ("thread-1", "Partial output.", "interrupted"))

    async def test_native_turn_uses_reserve_only_before_side_effects(self):
        import time

        from test_codex_pool import fake_accounts

        root = self.root / ".codex"
        fake_accounts(root)
        pool = self.bot.CodexPool(root, {"enabled": True}, AsyncMock(), asyncio.Lock())
        accounts = pool.accounts()
        self.assertEqual(len(accounts), 2)
        async def sample(accounts_to_sample, selected_model):
            for account in accounts_to_sample:
                pool.cache[(account, selected_model)] = (
                    time.monotonic(),
                    SimpleNamespace(blocked=False, windows=[
                        SimpleNamespace(used=10, reset=time.time() + 300),
                    ]),
                )

        pool.refresh = sample
        for effects in (False, True):
            with self.subTest(effects=effects):
                pool.cooldowns.clear()
                selected = []

                async def run_turn(command, cwd, env, prompt, thread, images, model, effort, run,
                                   timeout, on_thread, error_text):
                    selected.append(Path(env["CODEX_HOME"]))
                    self.assertNotIn("OPENAI_API_KEY", env)
                    if len(selected) == 1:
                        run.effects_possible = effects
                        return "native-thread", "", error_text("failed", "usageLimitExceeded" if effects else "usage_limit_exceeded")
                    self.assertEqual(thread, "native-thread")
                    return thread, "done", None

                run = self.bot.Run()
                run.stream = self.draft
                with patch.dict(self.runtime, active_codex_pool=lambda: pool, run_turn=run_turn,
                                codex_env=lambda run_id: {"OPENAI_API_KEY": "fixture"}):
                    result = await self.bot.run_codex("request", run=run, timeout=4)
                self.assertEqual(selected[0], root)
                if effects:
                    self.assertEqual(len(selected), 1)
                    self.assertIn("usage limit", result[2])
                else:
                    self.assertEqual(selected[1], root / "accounts" / ".nook-pool" / accounts[1].ident)
                    self.assertEqual(result, ("native-thread", "done", None))

    def test_long_code_and_display_settings(self):
        code = "x" * 8300
        chunks = self.bot.split_text("```python\n" + code + "\n```", 3900)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(chunk.startswith("```python\n") and chunk.endswith("\n```") for chunk in chunks))
        self.assertEqual("".join(chunk.removeprefix("```python\n").removesuffix("\n```")
                                 for chunk in chunks), code)
        state = {}
        self.assertEqual(apply_action(state, "custom:stream:off"), "stream")
        self.assertEqual(state["reasoning_display"], "off")
        self.assertEqual(draft_markup("", "Thinking · 0:02", self.bot.rich_payload)["blocks"][0]["type"], "thinking")
