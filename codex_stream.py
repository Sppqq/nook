"""Codex App Server transport for interactive Telegram turns."""
import asyncio
import json
import logging
import re
from collections import OrderedDict

from agent_process import stop_process_group


log = logging.getLogger(__name__)


class BeforeTurnError(Exception):
    """App Server was unavailable before submitting the user's turn."""


class RpcError(Exception):
    pass


class AppServer:
    def __init__(self, process, notify):
        self.process = process
        self.notify = notify
        self.pending = {}
        self.sequence = 0
        self.closed = asyncio.get_running_loop().create_future()
        self.reader = asyncio.create_task(self.read())

    async def write(self, payload):
        self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        try:
            if self.closed.done():
                raise ConnectionError("App Server disconnected")
            await self.write(dict(id=identifier, method=method, params=params))
            return await future
        finally:
            self.pending.pop(identifier, None)

    async def read(self):
        try:
            async for line in self.process.stdout:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                except (ValueError, UnicodeError):
                    continue
                method, identifier = event.get("method"), event.get("id")
                if method and identifier is not None:
                    # Agent tools for this client use the existing non-interactive approval policy.
                    await self.write(dict(id=identifier, error=dict(
                        code=-32601, message="Client-side requests are unavailable")))
                elif method:
                    try:
                        self.notify(method, event.get("params") or {})
                    except (AttributeError, KeyError, TypeError, ValueError):
                        log.warning("Codex App Server notification had an unexpected shape")
                elif (future := self.pending.get(identifier)) and not future.done():
                    if "error" in event:
                        future.set_exception(RpcError(str(event["error"].get("message", ""))))
                    else:
                        future.set_result(event.get("result"))
        finally:
            if not self.closed.done():
                self.closed.set_result(None)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("App Server disconnected"))


TOOLS = {
    "commandExecution": ("Команда", "Command"),
    "fileChange": ("Изменение файлов", "File change"),
    "webSearch": ("Поиск", "Search"),
    "imageView": ("Просмотр изображения", "Image view"),
    "imageGeneration": ("Генерация изображения", "Image generation"),
    "mcpToolCall": ("Инструмент MCP", "MCP tool"),
    "dynamicToolCall": ("Инструмент", "Tool"),
    "contextCompaction": ("Сжатие контекста", "Context compaction"),
    "collabAgentToolCall": ("Субагенты", "Subagents"),
    "collabToolCall": ("Субагенты", "Subagents"),
    "subAgentActivity": ("Субагент", "Subagent"),
}


class TurnEvents:
    def __init__(self, run, stream):
        self.run = run
        self.stream = stream
        self.thread = None
        self.turn = None
        self.submitted = False
        self.pending_notifications = []
        self.done = asyncio.get_running_loop().create_future()
        self.errors = []
        self.messages = OrderedDict()

    def answer(self, partial=False):
        for phase in ("final_answer", "partial_answer", None, "commentary") if partial else ("final_answer", "partial_answer", None):
            for item in reversed(self.messages.values()):
                if item["phase"] == phase and item["text"].strip():
                    return item["text"]
        return ""

    def acknowledge(self, turn_id):
        self.turn = turn_id
        pending, self.pending_notifications = self.pending_notifications, []
        for method, params in pending:
            self.notify(method, params)

    def notify(self, method, params):
        if not self.submitted or params.get("threadId") != self.thread or self.done.done():
            return
        turn = params.get("turn") or {}
        identifier = params.get("turnId") or turn.get("id")
        if not identifier:
            return
        # A resumed thread can replay notifications for its previous turn.
        # Wait for the turn/start response before accepting any of them.
        if self.turn is None:
            self.pending_notifications.append((method, params))
            return
        if identifier != self.turn:
            return
        if method in ("item/started", "item/completed"):
            item = params["item"]
            kind = item["type"]
            if kind == "agentMessage":
                entry = self.messages.setdefault(item["id"], {"phase": None, "text": ""})
                entry["phase"] = item.get("phase")
                if item.get("text"):
                    entry["text"] = item["text"]
                if method == "item/completed" and entry["phase"] == "commentary" and entry["text"]:
                    self.stream.public_update(entry["text"])
                if self.answer(partial=True):
                    self.run.effects_possible = True
                    self.stream.answer(self.answer(), self.answer(partial=True))
            elif kind in TOOLS:
                self.run.effects_possible = True
                self.tool(item, method == "item/completed")
            elif kind == "reasoning" and method == "item/completed":
                for index, value in enumerate(item.get("summary") or []):
                    self.stream.summary((item["id"], index), value, replace=True)
        elif method == "item/reasoning/summaryTextDelta":
            self.stream.summary((params["itemId"], params["summaryIndex"]), params["delta"])
        elif method == "item/agentMessage/delta":
            entry = self.messages.setdefault(params["itemId"], {"phase": None, "text": ""})
            entry["text"] += params["delta"]
            self.run.effects_possible = True
            self.stream.answer(self.answer(), self.answer(partial=True))
        elif method == "item/mcpToolCall/progress":
            self.stream.activity(params["itemId"], "Инструмент MCP · выполняется", "MCP tool · running")
        elif method == "turn/plan/updated":
            plan = params.get("plan") or []
            done = sum(step.get("status") == "completed" for step in plan)
            if plan:
                self.stream.activity("plan", f"План · {done}/{len(plan)}", f"Plan · {done}/{len(plan)}")
        elif method == "error" and not params.get("willRetry"):
            self.errors.append(str((params.get("error") or {}).get("message", "")))
        elif method == "turn/completed":
            for item in turn.get("items") or []:
                if item.get("type") == "agentMessage" and item.get("text"):
                    self.messages[item["id"]] = {"phase": item.get("phase"), "text": item["text"]}
            self.done.set_result(turn)

    def tool(self, item, completed):
        kind = item["type"]
        ru, en = TOOLS[kind]
        is_check = kind == "commandExecution" and re.search(
            r"\b(pytest|unittest|py_compile|shellcheck|tsc|ruff)\b|\b(npm|pnpm|cargo|go)\s+test\b",
            item.get("command") or "",
        )
        if is_check:
            ru, en = "Проверка", "Check"
        elif kind == "commandExecution":
            actions = {action.get("type") for action in (item.get("commandActions") or [])
                       if isinstance(action, dict)}
            ru, en = {
                "read": ("Чтение файлов", "Reading files"),
                "search": ("Поиск по файлам", "Searching files"),
                "listFiles": ("Просмотр списка файлов", "Listing files"),
            }.get(next(iter(actions)) if len(actions) == 1 else None, (ru, en))
        elif kind == "fileChange" and isinstance(item.get("changes"), list):
            count = len(item["changes"])
            if count:
                ru, en = f"Правки · файлов {count}", f"Editing · {count} files"
        failed = ((item.get("exitCode") not in (None, 0))
                  or item.get("status") in ("failed", "declined", "errored")
                  or item.get("success") is False)
        suffix = (" · ошибка", " · failed") if failed else (
            (" · готово", " · done") if completed else (" · выполняется", " · running"))
        short = (ru + suffix[0], en + suffix[1])
        if is_check and completed:
            short = ("Проверка не прошла", "Check failed") if failed else ("Проверка пройдена", "Check passed")
        if kind.startswith("collab"):
            states = [agent.get("status") for agent in (item.get("agentsStates") or {}).values()]
            if states:
                active = sum(state in ("pendingInit", "running") for state in states)
                done = states.count("completed")
                failed = sum(state in ("errored", "interrupted", "shutdown", "notFound") for state in states)
                suffix = (f" · работают {active}, готово {done}, прервано или с ошибкой {failed}",
                          f" · running {active}, done {done}, stopped or failed {failed}")
                if active:
                    short = (f"Субагенты в работе: {active}", f"Subagents running: {active}")
        self.stream.activity(item["id"], ru + suffix[0], en + suffix[1], short=short)


async def launch(command, cwd, env):
    return await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env, start_new_session=True, limit=16 * 1024 * 1024,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )


async def initialize(rpc):
    await rpc.request("initialize", {"clientInfo": {"name": "domovoy", "version": "1"}})
    await rpc.write(dict(method="initialized", params={}))


async def recover_completed_turn(command, cwd, env, events):
    process = None
    rpc = None
    try:
        async with asyncio.timeout(12):
            process = await launch(command, cwd, env)
            rpc = AppServer(process, lambda method, params: None)
            await initialize(rpc)
            result = await rpc.request("thread/turns/list", dict(
                threadId=events.thread, limit=5, sortDirection="desc"))
            turn = next((entry for entry in result["data"] if entry["id"] == events.turn), None)
            if not turn or turn["status"] != "completed":
                return False
            result = await rpc.request("thread/items/list", dict(
                threadId=events.thread, turnId=events.turn, limit=40, sortDirection="desc"))
            events.notify("turn/completed", dict(threadId=events.thread, turn={
                **turn, "items": [entry["item"] for entry in reversed(result["data"])],
            }))
            return bool(events.answer())
    except (TimeoutError, OSError, RpcError, KeyError, TypeError):
        return False
    finally:
        if rpc:
            rpc.reader.cancel()
            await asyncio.gather(rpc.reader, return_exceptions=True)
        if process:
            await stop_process_group(process)


async def run_turn(command, cwd, env, prompt, thread, images, model, effort, run,
                   timeout, on_thread, error_text):
    if run.cancelled:
        return thread, "", error_text("interrupted", "")
    try:
        process = await launch(command, cwd, env)
    except OSError as exc:
        raise BeforeTurnError() from exc
    events = TurnEvents(run, run.stream)
    rpc = AppServer(process, events.notify)
    stopped = asyncio.Event()
    run.proc, run.cancel_hook = process, stopped.set
    stop = asyncio.create_task(stopped.wait())
    start = None
    status, diagnostic = "connection", ""

    async def open_thread():
        await initialize(rpc)
        params = dict(cwd=cwd, approvalPolicy="never", sandbox="danger-full-access")
        if model:
            params["model"] = model
        if thread:
            params.update(threadId=thread, excludeTurns=True)
        return await rpc.request("thread/resume" if thread else "thread/start", params)

    setup = asyncio.create_task(open_thread())
    try:
        async with asyncio.timeout(min(timeout, 45)):
            await asyncio.wait((setup, stop), return_when=asyncio.FIRST_COMPLETED)
            if run.cancelled:
                return thread, "", error_text("interrupted", "")
            result = await setup
            events.thread = result["thread"]["id"]
            if not events.thread or (thread and events.thread != thread):
                raise BeforeTurnError()
        if run.cancelled:
            return thread, "", error_text("interrupted", "")
        on_thread(events.thread)
        params = dict(threadId=events.thread, input=[
            dict(type="text", text=prompt, text_elements=[]),
            *(dict(type="localImage", path=str(image)) for image in images),
        ])
        if effort:
            params["effort"] = effort
        params["summary"] = "auto" if run.stream.mode == "detailed" else "none"
        events.submitted = True
        start = asyncio.create_task(rpc.request("turn/start", params))
        async with asyncio.timeout(timeout):
            first, _ = await asyncio.wait((start, stop), return_when=asyncio.FIRST_COMPLETED)
            if stop in first and not start.done():
                await asyncio.wait_for(asyncio.shield(start), 5)
            response = await start
            events.acknowledge(response["turn"]["id"])
            await asyncio.wait((events.done, stop, rpc.closed), return_when=asyncio.FIRST_COMPLETED)
        if stopped.is_set() and not events.done.done():
            async with asyncio.timeout(7):
                await rpc.request("turn/interrupt", dict(threadId=events.thread, turnId=events.turn))
                await asyncio.shield(events.done)
        if events.done.done():
            turn = events.done.result()
            status = turn["status"]
            error = turn.get("error") or {}
            diagnostic = " ".join(str(value) for value in
                                  (error.get("codexErrorInfo"), error.get("message"), *events.errors) if value)
        elif run.cancelled:
            status = "interrupted"
    except (TimeoutError, ConnectionError, OSError, RpcError, KeyError, TypeError) as exc:
        if not events.submitted and not run.cancelled:
            raise BeforeTurnError() from exc
        if run.cancelled:
            status = "interrupted"
        elif isinstance(exc, TimeoutError):
            status = "timeout"
            if events.turn and not rpc.closed.done():
                try:
                    async with asyncio.timeout(4):
                        await rpc.request("turn/interrupt", dict(threadId=events.thread, turnId=events.turn))
                        await asyncio.shield(events.done)
                except (TimeoutError, OSError, RpcError):
                    pass
        elif isinstance(exc, RpcError):
            status, diagnostic = "failed", str(exc)
    finally:
        if status in ("connection", "timeout") and events.submitted:
            run.effects_possible = True
        run.proc, run.cancel_hook = None, None
        tasks = [task for task in (setup, start, stop, rpc.reader) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await stop_process_group(process)
    if status == "connection" and events.turn and not run.cancelled:
        if await recover_completed_turn(command, cwd, env, events):
            status = "completed"
    return events.thread or thread, events.answer(partial=status != "completed"), error_text(status, diagnostic)
