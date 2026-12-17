"""One private parent/worker channel per active job. All state lives on the event loop."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import Message, TextPart
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_context import AgentContextWrapper, AstrAgentContext
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.provider.entities import ProviderRequest

from .delegation import JobFailure
from .language import CHAT_CHARS, msg, worker_chat_prompt, worker_schema
from .policy import clean


def _text(value):
    text = clean(value)
    if not 0 < len(text) <= CHAT_CHARS or re.search(r"</?think\b", text, re.I):
        raise JobFailure("bad_message")
    return text


class JobNotice(asyncio.Event):
    """One durable unread flag, with transient listeners for multi-job waits."""

    def __init__(self):
        super().__init__()
        self.listeners: set[asyncio.Event] = set()
        self.since = 0.0

    def set(self):
        if not self.is_set():
            self.since = time.monotonic()
        super().set()
        for listener in self.listeners:
            listener.set()


class Dialogue:
    """Question IDs are internal. Each side can have one unanswered question."""

    def __init__(self, settings, notice=None):
        self.settings = settings
        self.inbox = []
        self.media = []
        self.outbox = []
        self.pending = None  # worker asks parent
        self.asked = None  # parent asks worker
        self.delivered = 0
        self.last_worker_message = None
        self.sequence = 0
        self.incoming = asyncio.Event()
        self.notice = notice if notice is not None else JobNotice()
        self.sealed = False
        self.wait_until = None

    def close(self):
        self.sealed = True
        self.inbox.clear()
        self.media.clear()
        self.last_worker_message = None
        self.notice.set()
        self.incoming.set()

    def _make(self, kind, text, reply=None):
        self.sequence += 1
        item = {"id": self.sequence, "kind": kind, "message": text}
        if reply:
            item["reply_to"] = reply["id"]
        return item

    def send(self, kind, value, keys=(), media=()):
        """Parent writes synchronously before awaiting. No interleaved mutation."""
        if self.sealed:
            raise JobFailure("job_closed")
        text = _text(value)
        if kind not in ("instruction", "question", "answer"):
            raise JobFailure("bad_kind")
        if kind == "answer" and not self.pending:
            raise JobFailure("no_question")
        if kind == "question" and self.asked:
            raise JobFailure("already_asked")
        if (
            self.inbox
            and self.inbox[-1].get("image_ids", ()) == keys
            and (self.inbox[-1]["kind"], self.inbox[-1]["message"])
            == (
                kind,
                text,
            )
        ):
            return self.inbox[-1]["id"]
        item = self._make(kind, text, self.pending if kind == "answer" else None)
        if kind == "answer":
            self.pending = None
            self.wait_until = None
        if kind == "question":
            self.asked = item
        if keys:
            if len(self.media) + len(media) > 8:
                raise JobFailure("input_size")
            item["image_ids"] = keys
            self.media.extend(media)
        self.inbox.append(item)
        self.incoming.set()
        return item["id"]

    @property
    def redirect(self):
        # Don't start old actions while an updated brief is waiting.
        return any(m["kind"] != "question" for m in self.inbox)

    def receive(self):
        batch = self.inbox
        self.inbox = []
        self.incoming.clear()
        self.delivered = batch[-1]["id"]
        text = (
            msg(self.settings, "from_parent")
            + "\n"
            + json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
        )

        if self.media:
            parts, self.media = self.media, []
            return [TextPart(text=text), *parts]
        return text

    def post(self, kind, value):
        """The worker never chooses a recipient and never blocks on a question."""
        if self.sealed:
            raise JobFailure("job_closed")
        text = _text(value)
        if kind not in ("question", "update", "answer"):
            raise JobFailure("bad_kind")
        if kind == "answer" and (not self.asked or self.asked["id"] > self.delivered):
            raise JobFailure("no_question")
        if kind == "question" and self.pending:
            raise JobFailure("already_asked")
        if self.redirect:
            return msg(self.settings, "redirect")
        item = self._make(kind, text, self.asked if kind == "answer" else None)
        if kind == "question":
            self.pending = item
        elif kind == "answer":
            self.asked = None
        self.outbox.append(item)
        self.notice.set()
        return msg(
            self.settings, "question_sent" if kind == "question" else "note_sent"
        )

    def worker_call(self, args):
        try:
            return self.post(args.get("kind"), args.get("message"))
        except JobFailure as exc:
            return msg(self.settings, str(exc))

    def view(self, summary=False):
        info = {"messaging": not self.sealed}
        if self.outbox:
            info["unread"] = len(self.outbox)
        if self.pending:
            info["worker_question_id"] = self.pending["id"]
        if summary:
            return info
        if self.delivered or self.inbox:
            info["delivered_through"] = self.delivered
            if self.inbox:
                info["queued"] = len(self.inbox)
        if self.asked and not self.sealed:
            info["awaiting_reply_to"] = self.asked["id"]
        # Retain unread messages and the latest status, without accumulating
        # a second copy of the full conversation in long-running jobs.
        new, self.outbox = self.outbox, []
        if new:
            info["worker_messages"] = new
            if not self.sealed:
                self.last_worker_message = new[-1]
        elif self.last_worker_message and self.last_worker_message is not self.pending:
            info["last_worker_message"] = self.last_worker_message
        if self.pending and self.pending not in new:
            info["open_question"] = self.pending
        if self.pending and self.sealed:
            info["clarification"] = msg(self.settings, "unresolved")
        return info

    async def wait_for_answer(self, job):
        # Invoked only when the worker has exhausted independent work.
        if self.inbox or not self.pending:
            return
        if self.wait_until is None:
            self.wait_until = min(
                time.monotonic() + self.settings["clarification_wait"],
                job.started + self.settings["task_timeout"] - 5,
            )
        seconds = self.wait_until - time.monotonic()
        if seconds <= 0:
            return
        old = job.phase
        job.phase = "waiting_parent"
        try:
            async with asyncio.timeout(seconds):
                await self.incoming.wait()
        except TimeoutError:
            pass
        finally:
            job.phase = old


@dataclass
class ParentLink(FunctionTool):
    channel: Any = field(default=None, repr=False)

    async def call(self, context, **kwargs):
        return self.channel.worker_call(kwargs)


class WorkerRunner(ToolLoopAgentRunner):
    """Worker-only adaptation of the 4.29.4 runner. No global runner patches."""

    def __init__(self, job, text_only, settings):
        super().__init__()
        self.job = job
        self.channel = job.dialogue
        self.text_only = text_only
        self.settings = settings
        self.export_reminded = False
        self.inactive_steps = 0

    async def step(self):
        # Append after the entire previous tool batch, preserving call/result pairs.
        # The native follow_up() only delivers if there is another tool result.
        if self.channel and self.channel.inbox:
            self.inactive_steps = 0
            self.run_context.messages.append(
                Message(role="user", content=self.channel.receive())
            )
        active_tools = self.req.func_tool
        if self.inactive_steps >= 2:
            # Two consecutive rounds with no accepted action or message.
            # Ask for a report instead of retrying a rejected tool indefinitely.
            self.req.func_tool = None
            self.run_context.messages.append(
                Message(role="user", content=msg(self.settings, "wrap_up"))
            )
        before = self._progress()
        async for part in super().step():
            yield part
        if self.channel and self.channel.inbox and active_tools:
            self.req.func_tool = active_tools
        if before == self._progress():
            self.inactive_steps += 1
        else:
            self.inactive_steps = 0

    def _progress(self):
        return (
            self.job.calls,
            self.job.bridge.steps if self.job.bridge else 0,
            self.job.workspace_steps,
            self.job.searches,
            self.channel.sequence if self.channel else 0,
        )

    async def _complete_with_assistant_response(self, llm_resp):
        ch = self.channel
        if (
            self.job.workspace
            and not self.job.report_only
            and self.job.workspace_steps
            and not self.job.workspace.project.files
            and not self.export_reminded
            and self.req.func_tool
            and self.inactive_steps == 0
            and not (ch and (ch.pending or ch.inbox))
            and llm_resp.role != "err"
        ):
            # Give a worker that wrote files but forgot the export one chance to fix it.
            self.export_reminded = True
            if llm_resp.completion_text:
                self.run_context.messages.append(
                    Message(role="assistant", content=llm_resp.completion_text)
                )
            self.run_context.messages.append(
                Message(
                    role="user",
                    content=self.settings.tr(
                        "交付清单仍为空。若已完成文件，请先用 desk_export 导出需要交付的文件或目录，再写报告。若无法完成，说明原因。",
                        "The deliverable list is empty. If the files are ready, use desk_export on the requested file or directory before reporting. Otherwise explain the blocker.",
                    ),
                )
            )
            return
        if ch is None:
            return await super()._complete_with_assistant_response(llm_resp)
        text = llm_resp.completion_text or ""
        # Providers explicitly lacking tool support may send a single JSON envelope.
        if self.text_only and text.lstrip().startswith("{") and '"desk_parent"' in text:
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, dict) and set(data) == {"desk_parent", "message"}:
                ack = ch.worker_call(
                    {"kind": data["desk_parent"], "message": data["message"]}
                )
                self.run_context.messages.extend(
                    [
                        Message(role="assistant", content=text),
                        Message(role="user", content=ack),
                    ]
                )
                return
        await ch.wait_for_answer(self.job)
        if ch.inbox:
            # A reply or redirect arrived while the model was drafting. Keep that
            # draft in the worker context and give the pending input another step.
            if text:
                self.run_context.messages.append(
                    Message(role="assistant", content=text)
                )
            return
        ch.sealed = True
        await super()._complete_with_assistant_response(llm_resp)


async def run_worker(desk, event, job, profile, brief, prompt, tools, tool_seconds):
    settings = desk.settings
    provider = desk.context.get_provider_by_id(profile.provider)
    modes = provider.provider_config.get("modalities")
    text_only = bool(modes and "tool_use" not in modes)
    if job.dialogue:
        if not text_only:
            desc, params = worker_schema(settings)
            tools.append(
                ParentLink(
                    name="desk_parent",
                    description=desc,
                    parameters=params,
                    channel=job.dialogue,
                )
            )
        prompt += "\n" + worker_chat_prompt(settings, text_only)
    runner = WorkerRunner(job, text_only, settings)
    request = ProviderRequest(
        prompt=brief,
        image_urls=job.bridge.initial[0],
        contexts=[],
        system_prompt=prompt,
        func_tool=ToolSet(tools) if tools else None,
    )
    context = AgentContextWrapper(
        context=AstrAgentContext(context=desk.context, event=event),
        tool_call_timeout=tool_seconds,
    )
    await runner.reset(
        provider=provider,
        request=request,
        run_context=context,
        tool_executor=FunctionToolExecutor(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
        request_max_retries=1,
    )
    # The job's outer asyncio.timeout and cancellation cover the full loop.
    # Stepping directly avoids imposing a second, count-based deadline.
    while not runner.done():
        async for _ in runner.step():
            pass
    return runner.get_final_llm_resp()
