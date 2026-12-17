"""Agent Desk for AstrBot 4.29.4."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.provider import Provider
from astrbot.core.tools.web_search_tools import WEB_SEARCH_TOOL_NAMES
from astrbot.core.utils.active_event_registry import active_event_registry

from .delegation import (
    JobFailure,
    authorize,
    browser_for,
    choices,
    owner,
    reserve_browser,
    selected,
    snapshot,
    still_visible,
)
from .dialogue import Dialogue, JobNotice
from .github import Source
from .language import (
    GITHUB,
    MAX_WATCH,
    NAMES,
    SEND_FILE,
    WAIT_ANY,
    guide,
    msg,
    public,
    schema,
)
from .policy import BROWSER, Settings, clean, digest
from .research import configured_search, search_for, work
from .workspace import Workspace, disk, shell_access

KEY = "astrbot_plugin_agent_desk:turn"
MAX_STORED = 512
BATCH_SIZE = 3


@dataclass
class Tool(FunctionTool):
    desk: Any = field(default=None, repr=False)

    async def call(self, context, **kwargs):
        return await self.desk.handle(self.name, context, kwargs)


@dataclass
class Turn:
    request: Any
    user: str
    scope: str
    runner: Any = None
    starts: dict = field(default_factory=dict)
    reserved: Any = None
    grants: dict = field(default_factory=dict)
    browser_reserved: bool = False
    search: Any = None
    messaging: bool = False
    native: bool = False
    github: bool = False

    @property
    def func_tool(self):
        if self.reserved is not None:
            return self.reserved
        if self.search and still_visible(self.request.func_tool, self.search):
            return ToolSet([self.search])
        return self.request.func_tool


@dataclass
class Job:
    id: str
    user: str
    scope: str
    agent: str
    restricted: bool
    started: float = field(default_factory=time.monotonic)
    state: str = "running"
    phase: str = "queued"
    searches: int = 0
    plugins: tuple = ()
    browser_owner: str = ""
    calls: int = 0
    observed: bool = False
    finished: float = 0
    task: Any = None
    report: str = ""
    shortened: bool = False
    error: str = ""
    dialogue: Dialogue | None = None
    notice: JobNotice = field(default_factory=JobNotice, repr=False)

    native: bool = False
    workspace: Any = None
    workspace_steps: int = 0
    source: Source | None = None
    snapshot: dict | None = None
    inspected: bool = False
    browser_search: bool = False
    search_hits: bool = False

    project: Any = None
    sending: int = 0
    retired: bool = False

    @property
    def report_only(self):
        return self.source is not None and self.source.output == "report"

    def release(self):
        self.retired = True
        if self.project and not self.sending:
            self.project.close()
            self.project = None

    def finish(self, state, error=""):
        # Cancellation can reach both the coroutine and its done callback.
        if self.finished:
            return
        self.finished = time.monotonic()
        self.state = state
        self.error = error
        if self.dialogue:
            self.dialogue.close()
        else:
            self.notice.set()


def encode(**items):
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.settings = Settings(config)
        self.jobs = {}
        self.gate = asyncio.Lock()
        self.cleaner = None
        self.closed = False

    async def initialize(self):
        tools = []
        for name in NAMES:
            desc, params = schema(self.settings, name)
            tools.append(
                Tool(name=name, parameters=params, description=desc, desk=self)
            )
        self.context.add_llm_tools(*tools)
        self.cleaner = asyncio.create_task(self._clean(), name="agent-desk-cleanup")
        if self.settings.issues:
            logger.warning(
                "Agent Desk: invalid or duplicate enabled profile entries %s",
                self.settings.issues,
            )

    async def terminate(self):
        async with self.gate:
            self.closed = True
            tasks = [j.task for j in self.jobs.values() if j.task and not j.task.done()]
            if self.cleaner:
                tasks.append(self.cleaner)
            for task in tasks:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for job in self.jobs.values():
            job.release()
        self.jobs.clear()

    def _expire(self):
        before = time.monotonic() - self.settings["retention"] * 60
        for key, job in list(self.jobs.items()):
            if job.finished and job.finished <= before:
                self.jobs.pop(key).release()

    async def _clean(self):
        while True:
            await asyncio.sleep(30)
            self._expire()

    def _provider_ok(self, p):
        provider = self.context.get_provider_by_id(p.provider)
        if not isinstance(provider, Provider):
            return False
        cfg = provider.provider_config
        modes = cfg.get("modalities")
        return cfg.get("enable", True) is not False and (
            not (p.web or p.browser or p.developer) or not modes or "tool_use" in modes
        )

    def _roster(self, event, req):
        search = search_for(self.context, event, req.func_tool)
        profiles = [
            p
            for p in self.settings.profiles.values()
            if (not p.restricted or event.is_admin())
            and (not p.web or search)
            and self._provider_ok(p)
            and (not p.browser or BROWSER in choices(self, event, req, p))
        ]
        return profiles, search

    @filter.on_llm_request(priority=-1000)
    async def prepare(self, event, req):
        if not req.func_tool or not any(req.func_tool.get_tool(n) for n in NAMES):
            return
        s = self.settings
        sender = event.get_sender_id()
        available = {tool.name for tool in req.func_tool.tools if tool.active}
        usable = bool(
            s.enabled
            and not self.closed
            and sender
            and any(not p.restricted or event.is_admin() for p in s.profiles.values())
        )
        guard = getattr(
            self.context.get_llm_tool_manager(), "_check_tool_permission", None
        )
        if usable and guard and not event.is_admin():
            probe = SimpleNamespace(context=SimpleNamespace(event=event))
            denied = set()
            for n in NAMES:
                if n in available and await guard(n, probe):
                    denied.add(n)
            if denied:
                req.func_tool = ToolSet(
                    [t for t in req.func_tool.tools if t.name not in denied]
                )
                available -= denied
        dependent = set()
        if NAMES[2] not in available:
            dependent.update((NAMES[4], WAIT_ANY, SEND_FILE))
        if not any(
            p.developer and (not p.restricted or event.is_admin())
            for p in s.profiles.values()
        ):
            dependent.add(SEND_FILE)
        if not s.messaging:
            dependent.add(NAMES[4])
        if dependent:
            req.func_tool = ToolSet(
                [t for t in req.func_tool.tools if t.name not in dependent]
            )
            available -= dependent
        if usable:
            user = digest(event.get_platform_name(), sender)
            cid = getattr(getattr(req, "conversation", None), "cid", None)
            scope = digest(
                user,
                event.get_platform_id(),
                event.get_self_id(),
                event.unified_msg_origin,
                str(cid or ""),
            )
            previous = event.get_extra(KEY)
            turn = Turn(req, user, scope, messaging=NAMES[4] in available)
            if isinstance(previous, Turn) and previous.scope == scope:
                turn.starts = previous.starts
            turn.grants = await snapshot(self, event, req.func_tool)
            roster, search = self._roster(event, turn)
            turn.search = search
            if any(p.developer and p.shell == "auto" for p in roster):
                turn.native = await shell_access(self, event)
            turn.github = (
                GITHUB in available
                and NAMES[1] in available
                and NAMES[2] in available
                and any(p.github for p in roster)
            )
            if not turn.github and GITHUB in available:
                req.func_tool = ToolSet(
                    [t for t in req.func_tool.tools if t.name != GITHUB]
                )
                available.discard(GITHUB)
        if not usable or not roster or NAMES[2] not in available:
            # Do not register a task the model cannot retrieve. Status/cancel
            # remain usable when an already running worker becomes unavailable.
            blocked = set(NAMES) if not usable else {NAMES[1]}
            req.func_tool = ToolSet(
                [tool for tool in req.func_tool.tools if tool.name not in blocked]
            )
        if not usable:
            event.set_extra(KEY, None)
            return
        event.set_extra(KEY, turn)
        if roster and NAMES[1] in available and NAMES[2] in available:
            if (
                s.routing == "delegated"
                and search
                and any(p.web or p.browser_search for p in roster)
            ):
                # Preserve only the search object already granted to this request.
                # Do not change a shared tool, its active flag or another chat.
                from astrbot.core.astr_main_agent import WEB_SEARCH_CITATION_PROMPT

                turn.reserved = ToolSet([search])
                mgr = self.context.get_llm_tool_manager()

                def keep(tool):
                    if tool.name not in WEB_SEARCH_TOOL_NAMES:
                        return True
                    return tool is not mgr.get_builtin_tool(tool.name)

                req.func_tool = ToolSet(
                    [tool for tool in req.func_tool.tools if keep(tool)]
                )
                req.system_prompt = (req.system_prompt or "").replace(
                    WEB_SEARCH_CITATION_PROMPT, ""
                )
            if s.browser_routing == "delegated" and any(p.browser for p in roster):
                reserve_browser(turn)
            note = guide(
                s,
                [
                    public(
                        s,
                        p,
                        choices(self, event, turn, p),
                        native=turn.native,
                        search=bool(search),
                        github=turn.github,
                    )
                    for p in roster
                ],
                turn.messaging,
                wait_any=WAIT_ANY in available,
                send_file=SEND_FILE in available,
            )
            if note not in (req.system_prompt or ""):
                req.system_prompt = (req.system_prompt or "") + "\n" + note

    @filter.on_agent_begin()
    async def bind(self, event, run_context):
        # AstrBot's native handoffs can share the event. Only the main
        # run_context that entered this request can use its delegation tools.
        turn = event.get_extra(KEY)
        if isinstance(turn, Turn):
            turn.runner = run_context

    def _fail(self, code):
        return encode(
            state="error",
            code=code,
            message=msg(self.settings, code, cap=self.settings["brief_chars"]),
        )

    def _visible(self, job, turn, event):
        return job.scope == turn.scope and (not job.restricted or event.is_admin())

    def _info(self, job, *, summary=False):
        state = job.state
        obj = {
            "job_id": job.id,
            "agent": job.agent,
            "state": state,
            "elapsed_seconds": int((job.finished or time.monotonic()) - job.started),
            "searches": job.searches,
        }
        if job.project and state == "completed":
            if summary:
                obj["file_count"] = len(job.project.files)
            else:
                obj["files"] = [a.info() for a in job.project.files.values()]
        if job.snapshot:
            obj["github"] = job.snapshot
            obj["output"] = job.source.output
            obj["sandbox_enabled"] = job.native
        if job.browser_search:
            obj["browser_action_confirmed"] = job.observed
            obj["search_results_found"] = job.search_hits
        if job.workspace_steps:
            obj["workspace_steps"] = job.workspace_steps
        if job.plugins:
            obj.update(plugins=job.plugins, plugin_calls=job.calls)
        if state == "running":
            obj["phase"] = msg(self.settings, job.phase)
        if summary and job.notice.is_set():
            obj["ready"] = True
        if job.dialogue:
            obj.update(job.dialogue.view(summary))
        elif state == "running":
            obj["messaging"] = False
        if job.error:
            obj["code"] = job.error
        if not summary:
            prompt = job.error or state
            if state == "running" and job.dialogue and job.dialogue.pending:
                prompt = "reply_needed"
            obj["message"] = msg(self.settings, prompt)
            if state == "completed" and job.browser_search and not job.observed:
                obj["message"] = msg(self.settings, "snippets_only")
            if state == "completed" or job.error == "no_export":
                obj["report"] = job.report
                if job.shortened:
                    obj["notice"] = msg(self.settings, "truncated")
            # Reading details acknowledges the current messages / final state.
            # A roster listing never consumes an event or a report.
            job.notice.clear()
        return obj

    @staticmethod
    def _wait_seconds(context, wait):
        return max(0.0, min(wait, float(context.tool_call_timeout) - 2.0))

    async def _wait_any(self, turn, context, ids, wait, guard):
        """Observe one snapshot of this user's jobs. Wait without polling."""
        event = context.context.event
        status = turn.request.func_tool.get_tool(NAMES[2])
        if (
            not status
            or not status.active
            or (guard and await guard(NAMES[2], context))
        ):
            return self._fail("denied")
        if (
            not isinstance(ids, list)
            or len(ids) > MAX_WATCH
            or any(not clean(i) for i in ids)
        ):
            return self._fail("bad_ids")
        if ids:
            watched = []
            for jid in dict.fromkeys(clean(i) for i in ids):
                job = self.jobs.get(jid)
                if not job or not self._visible(job, turn, event):
                    return self._fail("missing")
                watched.append(job)
        else:
            watched = [
                j
                for j in self.jobs.values()
                if self._visible(j, turn, event)
                and (not j.finished or j.notice.is_set())
            ]

        def priority(job):
            question = job.state == "running" and job.dialogue and job.dialogue.pending
            return (0 if question else 1 if job.error else 2, job.notice.since)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait_seconds(context, wait)
        wake = asyncio.Event()
        # Check and subscribe in one synchronous stretch on the job event loop.
        # Concurrent readers may consume the first event, so re-check on wake.
        try:
            while True:
                if not all(self._visible(j, turn, event) for j in watched):
                    return self._fail("missing")
                ready = sorted((j for j in watched if j.notice.is_set()), key=priority)
                active = [j for j in watched if not j.finished]
                remaining = deadline - loop.time()
                if ready or not active or remaining <= 0:
                    break
                wake.clear()
                for j in active:
                    j.notice.listeners.add(wake)
                try:
                    async with asyncio.timeout(remaining):
                        await wake.wait()
                except TimeoutError:
                    pass
                if guard and (
                    await guard(WAIT_ANY, context) or await guard(NAMES[2], context)
                ):
                    return self._fail("denied")
        finally:
            for j in watched:
                j.notice.listeners.discard(wake)

        # Select and acknowledge atomically. Leave overflow unread for the next call.
        more = max(0, len(ready) - BATCH_SIZE)
        state = "ready" if ready else "running" if active else "idle"
        return encode(
            state=state,
            events=[self._info(j) for j in ready[:BATCH_SIZE]],
            running_ids=[j.id for j in active],
            more_ready=more,
            message=msg(self.settings, "any_more" if more else "any_" + state),
        )

    async def _send_file(self, turn, context, args, guard):
        """Resolve only issued handles. Never open a model-supplied host path."""
        event = context.context.event
        status = turn.request.func_tool.get_tool(NAMES[2])
        if (
            not status
            or not status.active
            or (guard and await guard(NAMES[2], context))
        ):
            return self._fail("denied")
        path = args.get("path")
        resend = args.get("resend", False)
        if (
            not isinstance(path, str)
            or not path.startswith("desk://")
            or type(resend) is not bool
        ):
            return self._fail("invalid_export")
        self._expire()
        job = self.jobs.get(path[7:].partition("/")[0])
        if (
            not job
            or not self._visible(job, turn, event)
            or job.state != "completed"
            or not job.project
        ):
            return self._fail("invalid_export")
        item = job.project.files.get(path)
        if not item:
            return self._fail("invalid_export")
        if item.state == "sending":
            return self._fail("sending")
        if item.state != "ready" and not resend:
            return self._fail("sent_before")
        # Reserve before the first await. Expiry or reload defers unlinking
        # until any in-flight adapter finishes reading the file.
        item.state = "sending"
        job.sending += 1
        try:
            if (
                not await disk(item.intact)
                or self.closed
                or job.retired
                or not self._visible(job, turn, event)
            ):
                item.state = "unavailable"
                return self._fail("invalid_export")
            async with asyncio.timeout(max(1, min(60, context.tool_call_timeout - 2))):
                await event.send(
                    MessageChain([File(name=item.file.name, file=str(item.file))])
                )
            item.state = "submitted"
        except Exception:
            item.state = "uncertain"
        finally:
            if item.state == "sending":
                item.state = "uncertain"
            job.sending -= 1
            if job.retired:
                job.release()
        return encode(
            state=item.state,
            job_id=job.id,
            name=item.file.name,
            message=msg(self.settings, item.state),
        )

    async def handle(self, name, context, args):
        s = self.settings
        if self.closed or not s.enabled:
            return self._fail("disabled")
        event = context.context.event
        turn = event.get_extra(KEY)
        if (
            not isinstance(turn, Turn)
            or turn.runner is not context
            or not turn.request.func_tool
        ):
            return self._fail("denied")
        allowed = turn.request.func_tool.get_tool(name)
        if not allowed or not allowed.active:
            return self._fail("denied")
        try:
            # An explicit persona allowlist in 4.29.4 can supply raw plugin
            # tools rather than the normal permission-checking wrapper.
            guard = getattr(
                self.context.get_llm_tool_manager(), "_check_tool_permission", None
            )
            if guard and await guard(name, context):
                return self._fail("denied")
            self._expire()
            if name == SEND_FILE:
                return await self._send_file(turn, context, args, guard)
            if name == NAMES[0]:
                profiles, search = self._roster(event, turn)
                recent = [
                    self._info(j, summary=True)
                    for j in reversed(list(self.jobs.values()))
                    if self._visible(j, turn, event)
                ][:12]
                return encode(
                    agents=[
                        public(
                            s,
                            p,
                            choices(self, event, turn, p),
                            detail=True,
                            search=bool(search),
                            github=turn.github,
                            native=turn.native,
                        )
                        for p in profiles
                    ],
                    recent=recent,
                    remaining_this_message=max(0, s["per_turn"] - len(turn.starts)),
                    parallel_user=s["parallel_user"],
                    max_brief_chars=s["brief_chars"],
                )
            wait = args.get("wait_seconds", 40)
            if type(wait) is not int or not 0 <= wait <= 90:
                return self._fail("bad_wait")
            if name == WAIT_ANY:
                return await self._wait_any(
                    turn, context, args.get("job_ids", []), wait, guard
                )
            if name in (NAMES[1], GITHUB):
                source = None
                if name == GITHUB:
                    if not turn.github:
                        return self._fail("denied")
                    for dep in (NAMES[1], NAMES[2]):
                        tool = turn.request.func_tool.get_tool(dep)
                        if (
                            not tool
                            or not tool.active
                            or (guard and await guard(dep, context))
                        ):
                            return self._fail("denied")
                    source = Source.parse(args)
                admission = asyncio.create_task(self._submit(turn, event, args, source))
                try:
                    job = await asyncio.shield(admission)
                except asyncio.CancelledError:
                    await asyncio.gather(admission, return_exceptions=True)
                    raise
            else:
                job = self.jobs.get(clean(args.get("job_id")))
                if not job or not self._visible(job, turn, event):
                    return self._fail("missing")
            receipt = None
            if name == NAMES[4]:
                if not turn.messaging or not job.dialogue:
                    return self._fail("no_channel")
                if job.state != "running" or job.dialogue.sealed:
                    return self._fail("job_closed")
                if guard and await guard(NAMES[2], context):
                    return self._fail("denied")
                receipt = job.dialogue.send(args.get("kind"), args.get("message"))
            if name == NAMES[3]:
                if job.state == "running":
                    job.state = "stopping"
                    job.task.cancel()
                wait = 2
            if wait and not job.finished and job.task and not job.task.done():
                # A parent tool timeout must never cancel the underlying job.
                seconds = self._wait_seconds(context, wait)
                if seconds:
                    if job.dialogue and name != NAMES[3]:
                        # A question/update releases the parent before job completion.
                        try:
                            async with asyncio.timeout(seconds):
                                await job.dialogue.notice.wait()
                        except TimeoutError:
                            pass
                    else:
                        await asyncio.wait({job.task}, timeout=seconds)
            info = self._info(job)
            if receipt is not None:
                info["sent_id"] = receipt
                info["delivery"] = (
                    "passed_to_worker"
                    if job.dialogue.delivered >= receipt
                    else "queued"
                    if job.state == "running"
                    else "undelivered"
                )
            return encode(**info)
        except JobFailure as exc:
            return self._fail(str(exc))
        except Exception as exc:  # noqa: BLE001 - never expose provider payloads
            logger.error("Agent Desk tool failure: %s", type(exc).__name__)
            return self._fail("internal")

    async def _submit(self, turn, event, args, source=None):
        s = self.settings
        brief = clean(args.get("brief"))
        alias = clean(args.get("agent")).casefold()
        if not 0 < len(brief) <= s["brief_chars"]:
            raise JobFailure("brief")
        keys = selected(args)
        key = digest(alias, brief, keys, source.identity() if source else None)
        async with self.gate:
            if (
                self.closed
                or active_event_registry.get_background_stop_signal(event).is_set()
            ):
                raise JobFailure("disabled")
            profiles, search = self._roster(event, turn)
            profile = next((p for p in profiles if p.name.casefold() == alias), None)
            if not profile:
                raise JobFailure("unavailable")
            if source and not profile.github:
                raise JobFailure("repo_denied")
            if key in turn.starts:
                job = self.jobs.get(turn.starts[key])
                if not job:
                    raise JobFailure("missing")
                return job
            if len(turn.starts) >= s["per_turn"]:
                raise JobFailure("turn")
            live = [j for j in self.jobs.values() if not j.finished]
            if sum(j.user == turn.user for j in live) >= s["parallel_user"]:
                raise JobFailure("user_busy")
            if len(live) >= s["parallel_total"]:
                raise JobFailure("total_busy")
            grants = await authorize(self, event, turn, profile, keys)
            browser = browser_for(grants)
            browser_owner = digest(browser.owner(event)) if browser else ""
            if browser and any(j.browser_owner == browser_owner for j in live):
                raise JobFailure("browser_busy")
            if (
                self.closed
                or active_event_registry.get_background_stop_signal(event).is_set()
            ):
                raise JobFailure("disabled")
            if len(self.jobs) >= MAX_STORED:
                oldest = min(
                    (j for j in self.jobs.values() if j.finished),
                    key=lambda j: j.finished,
                )
                self.jobs.pop(oldest.id).release()
            notice = JobNotice()
            job = Job(
                secrets.token_hex(8),
                turn.user,
                turn.scope,
                profile.name,
                profile.restricted,
                plugins=keys,
                browser_owner=browser_owner,
                source=source,
                browser_search=bool(profile.browser_search and search),
                native=profile.developer
                and profile.shell == "auto"
                and turn.native
                and (source is None or source.run_code),
                notice=notice,
                dialogue=Dialogue(s, notice) if turn.messaging else None,
            )
            self.jobs[job.id] = job
            turn.starts[key] = job.id
            task = asyncio.create_task(
                self._execute(event, job, profile, brief, search, grants),
                name="agent-desk-" + job.id,
            )
            job.task = task
            task.add_done_callback(lambda t: self._finished(job, t))
            active_event_registry.register_background_task(event, task)
            return job

    def _finished(self, job, task):
        if task.cancelled():
            job.finish("cancelled")
        elif task.exception() or not job.finished:
            job.finish("failed", "internal")
        job.task = None
        if job.state != "completed":
            job.release()

    async def _execute(self, event, job, profile, brief, search, grants):
        try:
            async with asyncio.timeout(self.settings["task_timeout"]):
                if profile.developer:
                    job.workspace = Workspace(self, job, event)
                    if job.source:
                        job.phase = "importing"
                        await job.workspace.import_source()
                result, shortened = await work(
                    self, event, job, profile, brief, search, grants
                )
                if job.workspace:
                    if job.report_only and not job.inspected:
                        raise JobFailure("repo_unread")
                    if not job.report_only and not job.workspace.project.files:
                        job.report, job.shortened = result, shortened
                        raise JobFailure("no_export")
                    await job.workspace.finish(True)
                    if job.workspace.project.files:
                        job.project = job.workspace.project
                    job.workspace = None
            if job.state != "running":
                job.finish("cancelled")
                return
            job.report, job.shortened = result, shortened
            job.finish("completed")
        except asyncio.CancelledError:
            job.finish("cancelled")
            raise
        except TimeoutError:
            job.finish("failed", "timeout")
        except JobFailure as exc:
            job.finish("failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - never expose provider payloads
            logger.warning("Agent Desk job %s: %s", job.id, type(exc).__name__)
            job.finish("failed", "provider_failed")
        finally:
            if job.workspace:
                await job.workspace.finish(False)
                job.workspace = None

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("agentdesk")
    async def diagnostics(self, event: AstrMessageEvent):
        """分工助手状态 / Agent Desk diagnostics"""
        if not event.is_admin():
            return
        s = self.settings
        lines = [
            s.tr("分工助手", "Agent Desk")
            + " · "
            + (s.tr("已启用", "Enabled") if s.enabled else s.tr("已关闭", "Disabled"))
        ]
        if not s.profiles:
            lines.append(
                s.tr(
                    "请在插件配置中添加角色并选择聊天模型。",
                    "Add a profile and choose a chat provider in plugin settings.",
                )
            )
        for p in s.profiles.values():
            label = (
                s.tr("开发", "Developer")
                if p.developer
                else s.tr("浏览", "Browser")
                if p.browser
                else s.tr("检索", "Research")
                if p.web
                else s.tr("分析", "Analysis")
            )
            status = (
                s.tr("模型可用", "Provider ready")
                if self._provider_ok(p)
                else s.tr("请检查模型或工具调用能力", "Check provider or tool support")
            )
            if p.developer:
                native = p.shell == "auto" and await shell_access(self, event)
                status += " · " + (
                    s.tr("Linux 离线沙箱", "Offline Linux sandbox")
                    if native
                    else s.tr("内置文件命令", "Portable file commands")
                )
            if p.github:
                status += " · " + s.tr(
                    "可导入公开 GitHub 仓库", "Public GitHub imports enabled"
                )
            if p.browser_search:
                status += " · " + s.tr("可按需检索", "Optional built-in search")
            lines.append(f"{p.name} · {label} · {status}")
        if s.issues:
            lines.append(
                s.tr("无效或重名的已启用项序号 ", "Invalid or duplicate enabled rows ")
                + str(s.issues)
            )
        if any(p.web or p.browser_search for p in s.profiles.values()):
            engine = configured_search(self.context, event)
            if engine:
                lines.append(
                    s.tr("搜索配置 ", "Search configuration ")
                    + engine
                    + s.tr(
                        "（还需本轮工具授权）", " (also requires access in this turn)"
                    )
                )
            else:
                lines.append(
                    s.tr(
                        "当前会话未启用内置搜索或缺少搜索密钥。",
                        "Built-in search is off or the search key is missing in this chat.",
                    )
                )
        names = set()
        for raw in self.context.get_llm_tool_manager().func_list:
            meta = owner(self.context, event, raw)
            if meta:
                names.add(meta.name)
        if names:
            lines.append(
                s.tr(
                    "当前聊天的工具插件（还需本轮授权） ",
                    "Tool plugins in this chat (turn access also required) ",
                )
                + ", ".join(sorted(names))
            )
        running = sum(not j.finished for j in self.jobs.values())
        lines.append(s.tr("运行中 ", "Running ") + f"{running}/{s['parallel_total']}")
        event.set_result(event.plain_result("\n".join(lines)).use_t2i(False))
