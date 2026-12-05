"""One Telegram draft per interactive turn and its restart checkpoint."""
import asyncio
import json
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from pathlib import Path

import aiohttp


log = logging.getLogger(__name__)
TRANSPORT = (aiohttp.ClientError, TimeoutError, ValueError, OSError)
FENCE = re.compile(r"(?m)^[ \t]*```([^\n]*)$")
CREDENTIAL = re.compile(
    r"(?is)-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)"
    r"|(?i:\b(?:bearer|basic)\s+)[A-Za-z0-9._+/=-]+"
    r"|(?i:\b[\w-]*(?:password|passwd|secret|api[_-]?key|token|пароль|токен)[\w-]*)"
    r"[\"'`]?[ \t]*[:=][ \t]*(?:\"[^\"\n]*(?:\"|$)|'[^'\n]*(?:'|$)|`[^`\n]*(?:`|$)|"
    r"(?!\[)[^\s\"'`,;]+)"
    r"|\b(?:sk-[\w-]{8,}|gh[pousr]_[\w]{8,}|github_pat_[\w]{8,}|"
    r"AKIA[A-Z0-9]{12,}|eyJ[\w-]{8,}\.[\w.-]{5,}|\d{7,13}:[\w-]{15,})"
    r"|(?<=://)[^/@\s:]+:[^/@\s]+@"
)
PRIVATE = re.compile(r"(?<![\w/])(?:/home/|/root/|/run/user/|/etc/|/tmp/|~/)[^\s`<>\])]+")
LONG_TOKEN = re.compile(r"(?<![\w-])(?=[A-Za-z0-9_=-]{32,}\b)(?=[A-Za-z0-9_=-]*\d)[A-Za-z0-9_=-]+")


class TelegramAPIError(RuntimeError):
    def __init__(self, code, description, retry_after=None):
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after


def redact(text, configured, *, preview=False, live=False):
    for value in configured:
        text = text.replace(value, "[скрыто]")
        if live and any(char.isspace() for char in value):
            for length in range(min(len(text), len(value) - 1), 3, -1):
                if text.endswith(value[:length]):
                    text = text[:-length] + "[скрыто] "
                    break
    text = CREDENTIAL.sub("[скрыто]", text)
    if preview:
        text = LONG_TOKEN.sub("[скрыто]", PRIVATE.sub("[скрыто]", text))
    if live:
        # The last token might still be a prefix of a credential split over deltas.
        text = re.sub(r"\S+$", "", text)
    return text


def draft_markup(body, status, render):
    if not body:
        title, _, detail = status.partition("\n\n")
        return {"blocks": [{"type": "thinking", "text": title}] + (
            [{"type": "paragraph", "text": detail}] if detail else []
        ), "skip_entity_detection": True}
    if len(list(FENCE.finditer(body))) % 2:
        body += "\n```"
    return render(body, None)


def checkpoint(directory, identifier, data):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = directory / f"{identifier}.json"
    temporary = file.with_suffix(".tmp")
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(temporary, file)


class Draft:
    def __init__(self, chat, run, mode, english, rich, directory, configured, transport,
                 render, keyboard, cache, reply_to=None):
        self.chat, self.run = chat, run
        self.mode = mode if mode in ("detailed", "brief", "off") else "brief"
        self.english = english
        self.transport, self.render, self.keyboard, self.cache = transport, render, keyboard, cache
        self.configured = tuple(sorted({s for s in configured if isinstance(s, str) and len(s) >= 4},
                                       key=len, reverse=True))
        self.directory, self.reply_to = Path(directory), reply_to
        self.identifier = secrets.randbelow(2**31 - 1) + 1
        self.kind = "rich" if rich else "plain"
        self.phase = "active"
        self.started = time.monotonic()
        self.msg_id = None
        self.thread = None
        self.set_main = False
        self.steps, self.summaries = OrderedDict(), OrderedDict()
        self.body, self.partial = "", ""
        self.commentary = ""
        self.last = None
        self.saved = None
        self.task = None
        self.closed = False
        self.wake = asyncio.Event()
        self.previous_thread = None
        self.unformatted = False

    def translation(self, ru, en):
        return en if self.english else ru

    def safe(self, text, *, preview=False, live=False):
        return redact(text, self.configured, preview=preview, live=live)

    async def start(self):
        self.save()
        self.task = asyncio.create_task(self.loop())

    def answer(self, body, partial):
        self.body, self.partial = body, partial

    def public_update(self, text):
        if self.mode != "off":
            self.commentary = self.safe(text[:4000], preview=True, live=len(text) > 4000)

    def summary(self, key, delta, replace=False):
        if self.mode != "detailed":
            return
        previous, complete = self.summaries.get(key, ("", False))
        if complete and not replace:
            return
        self.summaries[key] = ((delta if replace else previous + delta)[:4001], replace)
        while len(self.summaries) > 5:
            self.summaries.popitem(last=False)

    def activity(self, key, ru, en, *, short=None):
        if self.mode == "off":
            return
        self.steps[key] = (self.translation(ru, en), self.translation(*(short or (ru, en))))
        self.steps.move_to_end(key)
        while len(self.steps) > 12:
            self.steps.popitem(last=False)

    async def step(self, line):
        # Legacy engines report free-form strings. Project only recognized operation categories.
        if line.startswith(("▸", "✓", "✗")):
            marker = line[0]
            labels = {
                "▸": ("Шаг выполняется", "Step running"),
                "✓": ("Шаг выполнен", "Step completed"),
                "✗": ("Шаг завершился с ошибкой", "Step failed"),
            }
            self.activity("legacy", *labels[marker])
        elif line.startswith("✎"):
            self.activity("legacy_files", "Изменены файлы", "Files changed")
        elif line.startswith("🔎"):
            self.activity("legacy_search", "Выполнен поиск", "Search completed")
        elif line.startswith("🔧"):
            self.activity("legacy_tool", "Сработал инструмент", "Tool called")

    def status(self):
        elapsed = int(time.monotonic() - self.started)
        timer = f" · {elapsed // 60}:{elapsed % 60:02d}"
        if self.mode == "off":
            return self.translation("Думаю", "Thinking") + timer
        stage = self.translation("Разбираю запрос", "Reviewing your request")
        if self.steps:
            _, stage = next(reversed(self.steps.values()))
        title = stage + timer
        lines = []
        if self.commentary:
            update = " ".join(self.commentary.split())
            lines.append(update if len(update) <= 220 else update[:220].rsplit(" ", 1)[0] + "…")
        if self.mode == "brief":
            return title + ("\n\n" + "\n".join(lines) if lines else "")
        lines.extend(full for full, _ in list(self.steps.values())[-4:])
        for value in [text for text, complete in self.summaries.values() if complete][-2:]:
            text = self.safe(value[:4000], preview=True, live=len(value) > 4000)
            text = re.sub(r"!?\[([^\]\n]+)\]\([^\n)]*\)", r"\1", text)
            text = re.sub(r"(?m)^\s*(?:#{1,6}|[-+>])\s+|\*{1,3}|`+|_{2,}|~~", "", text)
            summary = " ".join(text.split())
            if summary:
                lines.append(summary if len(summary) <= 320 else summary[:320].rsplit(" ", 1)[0] + "…")
        return title + ("\n\n" + "\n".join(lines) if lines else "")

    def save(self):
        data = dict(chat=self.chat, reply_to=self.reply_to, message=self.msg_id, thread=self.thread,
                    set_main=self.set_main, previous_thread=self.previous_thread, phase=self.phase, rich=self.kind == "rich", english=self.english,
                    partial=self.safe(self.partial[:24000], preview=True, live=True))
        if data != self.saved:
            try:
                checkpoint(self.directory, self.identifier, data)
                self.saved = data
            except OSError:
                log.warning("could not save Telegram draft checkpoint")

    def clear(self):
        try:
            (self.directory / f"{self.identifier}.json").unlink(missing_ok=True)
        except OSError:
            log.warning("could not clear Telegram draft checkpoint")

    async def loop(self):
        delay = 0.0
        while not self.closed and not self.run.cancelled:
            if delay:
                try:
                    await asyncio.wait_for(self.wake.wait(), delay)
                except TimeoutError:
                    pass
            self.save()
            if self.closed or self.run.cancelled:
                return
            try:
                await self.flush()
                delay = 1.1 if self.body else 2.0
            except TelegramAPIError as exc:
                delay = max(1.1, float(exc.retry_after or 0)) if exc.code == 429 else min(20, max(2, delay * 2))
            except TRANSPORT:
                delay = min(20, max(2, delay * 2))

    async def flush(self):
        status = self.status()
        body = self.safe(self.body[:12000], preview=True, live=True)
        if self.kind != "rich":
            body = body[:3600]
        if len(self.body) > (12000 if self.kind == "rich" else 3600):
            body += self.translation("\n\n… Продолжение будет в итоговом сообщении.",
                                     "\n\n… The rest will appear in the final reply.")
        content = body or status
        if self.last == content and time.monotonic() - self.last_at < 15:
            return
        common = dict(chat_id=self.chat, draft_id=self.identifier, can_stop=True, keep_on_stop=True)
        if self.kind == "rich":
            try:
                rich = (dict(blocks=[dict(type="paragraph", text=body)], skip_entity_detection=True)
                        if body and self.unformatted else draft_markup(body, status, self.render))
                await self.transport("sendRichMessageDraft", **common, rich_message=rich, _timeout=5)
            except TelegramAPIError as exc:
                if exc.code not in (400, 404, 405, 501):
                    raise
                if body and not self.unformatted and exc.code == 400:
                    self.unformatted = True
                    return
                self.kind = "plain"
                return
        elif self.kind == "plain":
            try:
                await self.transport("sendMessageDraft", **common, text=content, _timeout=5)
            except TelegramAPIError as exc:
                if exc.code not in (400, 404, 405, 501):
                    raise
                self.kind = "edit"
                return
        else:
            params = dict(chat_id=self.chat, text=content, reply_markup=self.keyboard(self.identifier), _timeout=5)
            if self.msg_id:
                try:
                    await self.transport("editMessageText", **params, message_id=self.msg_id)
                except TelegramAPIError as exc:
                    if exc.code != 400 or "not modified" not in str(exc):
                        raise
            elif self.kind == "edit":
                # A timed-out send may already have created a message. Never create a second placeholder.
                self.kind = "edit_pending"
                try:
                    message = await self.transport("sendMessage", **params, disable_notification=True,
                                                   reply_parameters=self.reply())
                    self.msg_id = message["message_id"]
                    self.save()
                except TelegramAPIError as exc:
                    if exc.code == 429:
                        self.kind = "edit"
                    raise
        self.last, self.last_at = content, time.monotonic()

    def reply(self):
        if self.reply_to:
            return {"message_id": self.reply_to, "allow_sending_without_reply": True}
        return None

    async def finish(self):
        self.closed = True
        self.wake.set()
        if self.task:
            # Give an already submitted edit/send a chance to acknowledge its message ID.
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 7)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            except Exception:
                log.warning("Telegram draft worker stopped unexpectedly")
        self.save()
