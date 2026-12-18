"""Agent Desk for AstrBot 4.29.4."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from copy import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from astrbot.api import AstrBotConfig, FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.provider import Provider
from astrbot.core.tools.web_search_tools import WEB_SEARCH_TOOL_NAMES
from astrbot.core.utils.active_event_registry import active_event_registry

from . import inputs
from .delegation import (
    JobFailure,
    authorize,
    browser_for,
    browser_surface,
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
    LIST_INPUTS,
    MAX_WATCH,
    NAMES,
    SEND_FILE,
    VIEW,
    WAIT_ANY,
    guide,
    msg,
    public,
    schema,
)
from .policy import BROWSER, Settings, clean, digest
from .project import MAX_STORED_BYTES
from .research import configured_search, search_for, work
from .vision import Bridge, display, preview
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
    current: tuple = ()
    can_list: bool = False
    can_view: bool = False
    allowed: frozenset[str] = frozenset()
    guidance: TextPart | None = field(default=None, repr=False)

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

    image_ids: tuple = ()
    file_ids: tuple = ()
    output: str = ""
    manifest: list = field(default_factory=list)
    bridge: Any = None
    can_share: bool = False
    shared: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)
    project: Any = None
    sending: int = 0
    retired: bool = False

    @property
    def report_only(self):
        return self.output == "report" or (
            self.source is not None and self.source.output == "report"
        )

    def release(self):
        self.retired = True
        self.shared.clear()
        self.notes.clear()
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
        self.bridge = None
        if state != "completed":
            self.shared.clear()
            self.notes.clear()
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
        self.shelf = inputs.Shelf()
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
        self.shelf.items.clear()

    def _expire(self):
        before = time.monotonic() - self.settings["retention"] * 60
        self.shelf.expire(before)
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

    def _vision_mode(self, event, profile, turn):
        if not turn.can_list:
            return None
        provider = self.context.get_provider_by_id(profile.provider)
        modes = provider.provider_config.get("modalities")
        if not modes:
            return "auto"
        if "image" in modes:
            return "native"
        cfg = self.context.get_config(umo=event.unified_msg_origin).get(
            "provider_settings", {}
        )
        return (
            "caption" if cfg.get("default_image_caption_provider_id") else "unavailable"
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

    @filter.custom_filter(inputs.StandaloneFile)
    async def remember_upload(self, event: AstrMessageEvent):
        s = self.settings
        if (
            self.closed
            or not s.enabled
            or not s.remember_uploads
            or not event.get_sender_id()
            or not any(
                p.developer and (not p.restricted or event.is_admin())
                for p in s.profiles.values()
            )
        ):
            return
        cid = await self.context.conversation_manager.get_curr_conversation_id(
            event.unified_msg_origin
        )
        _, scope = inputs.scope_for(event, cid)
        await self.shelf.receive(scope if cid else "pending:" + scope, event)

    @filter.on_llm_tool_respond()
    async def remember_tool(self, event, tool, tool_args, tool_result):
        turn = event.get_extra(KEY)
        if (
            isinstance(turn, Turn)
            and turn.can_list
            and not self.closed
            and tool.name not in NAMES
            and tool_result
            and not getattr(tool_result, "isError", False)
        ):
            self.shelf.capture(
                turn.scope,
                getattr(tool_result, "content", None) or [],
                event.is_admin(),
            )

    def _order_tools(self, req):
        # Some serializers retain registration order. Keep the original permission
        # wrappers and the relative order of all tools outside this plugin.
        def rank(tool):
            raw = getattr(tool, "_wrapped", tool)
            if isinstance(raw, Tool) and raw.desk is self and raw.name in NAMES:
                return NAMES.index(raw.name)
            return -1

        tools = req.func_tool.tools
        ordered = sorted(tools, key=rank)
        if any(a is not b for a, b in zip(ordered, tools)):
            # Reordering already validated tools needs no schema reconstruction.
            req.func_tool = copy(req.func_tool)
            req.func_tool.tools = ordered

    def _routes(self, event, req):
        """Select routes from configuration and the persona, before sender checks."""
        s = self.settings
        active = {t.name for t in req.func_tool.tools if t.active}
        search = search_for(self.context, event, req.func_tool)
        browser, names = browser_surface(self, event, req.func_tool)
        routes = [
            p
            for p in s.profiles.values()
            if (not p.web or search)
            and (
                not p.browser
                or (names and (not p.tools or names.intersection(p.tools)))
            )
            and self._provider_ok(p)
        ]
        # Only remove tools that have no configured route for *any* speaker.
        # Status/cancel stay available for existing jobs during a provider outage.
        blocked = set()
        if NAMES[2] not in active:
            blocked.update((NAMES[1], NAMES[4], WAIT_ANY, SEND_FILE, LIST_INPUTS, VIEW))
        if not any(p.developer for p in s.profiles.values()):
            blocked.add(SEND_FILE)
        if not s.messaging:
            blocked.add(NAMES[4])
        if not routes:
            blocked.add(NAMES[1])
        if NAMES[1] not in active - blocked or not any(p.github for p in routes):
            blocked.add(GITHUB)
        if blocked:
            req.func_tool = ToolSet(
                [t for t in req.func_tool.tools if t.name not in blocked]
            )
        return routes, search, browser, (active - blocked).intersection(NAMES)

    def _reserve(self, turn, routes, browser):
        """Reserve configured routes without granting any worker a new capability."""
        s = self.settings
        if (
            s.routing == "delegated"
            and turn.search
            and any(p.web or p.browser_search for p in routes)
        ):
            turn.reserved = ToolSet([turn.search])
            mgr = self.context.get_llm_tool_manager()

            def keep(tool):
                if tool.name not in WEB_SEARCH_TOOL_NAMES:
                    return True
                return tool is not mgr.get_builtin_tool(tool.name)

            req = turn.request
            req.func_tool = ToolSet([t for t in req.func_tool.tools if keep(t)])
        if s.browser_routing == "delegated" and any(p.browser for p in routes):
            reserve_browser(turn, browser)

    async def _allowed(self, event, available):
        # Preserve the exact schema and permission wrappers. Probe only for
        # guidance, asset handling and an upper bound on this turn's grants.
        guard = getattr(
            self.context.get_llm_tool_manager(), "_check_tool_permission", None
        )
        if not guard or event.is_admin():
            return frozenset(available)
        probe = SimpleNamespace(context=SimpleNamespace(event=event))
        return frozenset(
            [n for n in NAMES if n in available and not await guard(n, probe)]
        )

    # Reserve delegated tools before BrowserKit checks direct availability.
    @filter.on_llm_request(priority=1)
    async def prepare(self, event, req):
        previous = event.get_extra(KEY)
        if isinstance(previous, Turn) and previous.request is req:
            # Replaying the hook must not reissue attachment IDs or lose the
            # grants already reserved for the workers on this request.
            return
        if isinstance(previous, Turn) and previous.guidance is not None:
            # A shallow copy can share a previous request's temporary parts.
            req.extra_user_content_parts = [
                part
                for part in req.extra_user_content_parts
                if part is not previous.guidance
            ]
        if not req.func_tool or not any(req.func_tool.get_tool(n) for n in NAMES):
            return
        s = self.settings
        sender = event.get_sender_id()
        if self.closed or not s.enabled or not sender or not s.profiles:
            req.func_tool = ToolSet(
                [t for t in req.func_tool.tools if t.name not in NAMES]
            )
            event.set_extra(KEY, None)
            return

        routes, search, browser, available = self._routes(event, req)
        cid = getattr(getattr(req, "conversation", None), "cid", None)
        user, scope = inputs.scope_for(event, cid)
        turn = Turn(req, user, scope, search=search)
        if isinstance(previous, Turn) and previous.scope == scope:
            turn.starts = previous.starts

        allowed = turn.allowed = await self._allowed(event, available)
        eligible = any(
            not p.restricted or event.is_admin() for p in s.profiles.values()
        )
        status = eligible and NAMES[2] in allowed
        start = status and NAMES[1] in allowed
        turn.messaging = status and NAMES[4] in allowed
        turn.can_list = status and LIST_INPUTS in allowed
        turn.can_view = status and VIEW in allowed
        if turn.can_list:
            self._expire()
            turn.current = await self.shelf.receive(scope, event, req)
        roster = []
        if start:
            turn.grants = await snapshot(self, event, req.func_tool)
            roster, _ = self._roster(event, turn)
            if any(p.developer and p.shell == "auto" for p in roster):
                turn.native = await shell_access(self, event)
            turn.github = GITHUB in allowed and any(p.github for p in roster)
        if NAMES[1] in available:
            self._reserve(turn, routes, browser)
        event.set_extra(KEY, turn)
        self._order_tools(req)
        if NAMES[1] not in available:
            return

        if not eligible or not roster:
            note = msg(s, "denied" if eligible and not start else "no_access")
        else:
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
                        vision=self._vision_mode(event, p, turn),
                    )
                    for p in roster
                ],
                turn.messaging,
                wait_any=WAIT_ANY in allowed,
                send_file=SEND_FILE in allowed,
            )
            if turn.can_list:
                note += "\n" + msg(s, "input_guide")
                if turn.current:
                    note += " " + msg(s, "attached") + " " + ", ".join(turn.current)
            if turn.can_view:
                note += " " + msg(s, "view_guide")
        missing = []
        if turn.browser_reserved and not any(p.browser for p in roster):
            missing.append("BrowserKit")
        if turn.reserved is not None and not any(
            p.web or p.browser_search for p in roster
        ):
            missing.append(s.tr("内置搜索", "built-in search"))
        if missing:
            note += "\n" + ", ".join(missing) + " — " + msg(s, "route_denied")
        # All per-sender details belong to the current request only.
        turn.guidance = TextPart(text="[Agent Desk]\n" + note).mark_as_temp()
        req.extra_user_content_parts = [*req.extra_user_content_parts, turn.guidance]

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
        if job.file_ids:
            obj.update(
                inputs=job.manifest, output=job.output, sandbox_enabled=job.native
            )
        if job.image_ids:
            obj["image_ids"] = job.image_ids
        if job.shared and state in ("running", "completed"):
            if summary:
                obj["image_count"] = len(job.shared)
            else:
                obj["images"] = [
                    dict(image_id=k, note=job.notes[k]) for k in job.shared
                ]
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

    async def _send_file(self, turn, context, args):
        """Resolve only issued handles. Never open a model-supplied host path."""
        event = context.context.event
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

    async def _check_access(self, turn, context, guard, *names):
        """Check the original grant and current permissions, including raw tools."""
        for name in names:
            tool = turn.request.func_tool.get_tool(name)
            if (
                name not in turn.allowed
                or not tool
                or not tool.active
                or (guard and await guard(name, context))
            ):
                raise JobFailure("denied")

    def _check_role(self, event, alias):
        profile = self.settings.profiles.get(clean(alias).casefold())
        if profile and profile.restricted and not event.is_admin():
            raise JobFailure("admin_only")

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
        cid = getattr(getattr(turn.request, "conversation", None), "cid", None)
        if inputs.scope_for(event, cid)[1] != turn.scope:
            return self._fail("denied")
        try:
            # An explicit persona allowlist in 4.29.4 can supply raw plugin
            # tools rather than the normal permission-checking wrapper.
            guard = getattr(
                self.context.get_llm_tool_manager(), "_check_tool_permission", None
            )
            await self._check_access(turn, context, guard, name)
            if name in (NAMES[1], GITHUB):
                self._check_role(event, args.get("agent"))
            if not any(
                not p.restricted or event.is_admin() for p in s.profiles.values()
            ):
                if name == NAMES[0]:
                    return encode(agents=[], recent=[], message=msg(s, "no_access"))
                return self._fail("admin_only" if name == SEND_FILE else "no_access")
            if name == SEND_FILE and not any(
                p.developer and (not p.restricted or event.is_admin())
                for p in s.profiles.values()
            ):
                return self._fail("admin_only")
            if name in (
                NAMES[1],
                NAMES[4],
                GITHUB,
                LIST_INPUTS,
                VIEW,
                SEND_FILE,
                WAIT_ANY,
            ):
                await self._check_access(turn, context, guard, NAMES[2])
            self._expire()
            if name in (LIST_INPUTS, VIEW):
                if name == LIST_INPUTS:
                    if not turn.can_list:
                        return self._fail("denied")
                    offset = args.get("offset", 0)
                    if type(offset) is not int or offset < 0:
                        return self._fail("input_ids")
                    records = []
                    for a in inputs.allowed(self, turn, event):
                        if isinstance(a, inputs.Asset):
                            rec = a.info()
                            rec["current"] = a.id in turn.current
                            rec["age_seconds"] = int(time.monotonic() - a.created)
                            if rec["current"]:
                                rec["position"] = turn.current.index(a.id) + 1
                        else:
                            rec = dict(
                                id=a.path,
                                name=a.file.name,
                                bytes=a.size,
                                origin="export",
                                kind="file",
                            )
                        records.append(rec)
                    records.sort(key=lambda r: r.get("position", 100))
                    page = records[offset : offset + 24]
                    return encode(
                        inputs=page,
                        next_offset=offset + 24 if len(records) > offset + 24 else None,
                        workspace=msg(s, "local_guide")
                        if await inputs.local_root(self, turn, guard)
                        else False,
                    )
                if not turn.can_view:
                    return self._fail("denied")
                key = args.get("image_id")
                if not isinstance(key, str) or len(key) > 420:
                    return self._fail("input_ids")
                if not key.startswith("img_") and (
                    not turn.can_list or (guard and await guard(LIST_INPUTS, context))
                ):
                    return self._fail("denied")
                files = await inputs.resolve(self, turn, event, [key], inputs.IMAGE_MAX)
                selected_provider = event.get_extra("selected_provider")
                provider = (
                    self.context.get_provider_by_id(selected_provider)
                    if isinstance(selected_provider, str) and selected_provider
                    else await self.context.get_using_provider_async(
                        umo=event.unified_msg_origin
                    )
                )
                return await display(
                    self, event, provider, await disk(preview, files[0][2]), key
                )
            if name == SEND_FILE:
                return await self._send_file(turn, context, args)
            if name == NAMES[0]:
                profiles, search = self._roster(event, turn)
                if NAMES[2] not in turn.allowed or (
                    guard and await guard(NAMES[2], context)
                ):
                    return encode(agents=[], recent=[], message=msg(s, "denied"))
                if NAMES[1] not in turn.allowed or (
                    guard and await guard(NAMES[1], context)
                ):
                    profiles = []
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
                            vision=self._vision_mode(event, p, turn),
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
            if name in (NAMES[1], GITHUB, NAMES[4]) and (
                args.get("image_ids") or args.get("file_ids")
            ):
                dep = turn.request.func_tool.get_tool(LIST_INPUTS)
                if (
                    not turn.can_list
                    or not dep
                    or not dep.active
                    or (guard and await guard(LIST_INPUTS, context))
                ):
                    return self._fail("denied")
            if name in (NAMES[1], GITHUB):
                source = None
                if name == GITHUB:
                    if not turn.github:
                        return self._fail("denied")
                    await self._check_access(turn, context, guard, NAMES[1])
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
                keys = inputs.ids(args, "image_ids", 4)
                media = []
                if keys:
                    if len(job.dialogue.media) + len(keys) > 8:
                        return self._fail("input_size")
                    bridge = job.bridge
                    files = await inputs.resolve(
                        self, turn, event, keys, MAX_STORED_BYTES
                    )
                    media = await bridge.inbox(files)
                    if job.state != "running" or job.dialogue.sealed:
                        return self._fail("job_closed")
                    if event.is_admin():
                        job.restricted = True
                receipt = job.dialogue.send(
                    args.get("kind"), args.get("message"), keys, media
                )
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
            # Cancellation remains available without status access. Do not
            # disclose a finished report through the cancellation response.
            if name == NAMES[3] and (
                NAMES[2] not in turn.allowed
                or (guard and await guard(NAMES[2], context))
            ):
                return encode(job_id=job.id, state=job.state)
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
        images = inputs.ids(args, "image_ids", 4)
        files = inputs.ids(args, "file_ids", 8)
        output = (
            source.output
            if source
            else args.get("output", "report")
            if files or images
            else ""
        )
        run = (
            source.run_code
            if source
            else args.get("run_code", False)
            if files
            else True
        )
        if ((files or images) and output not in ("files", "report")) or type(
            run
        ) is not bool:
            raise JobFailure("input_ids")
        key = digest(
            alias,
            brief,
            keys,
            source.identity() if source else None,
            images,
            files,
            output,
            run,
        )
        async with self.gate:
            if (
                self.closed
                or active_event_registry.get_background_stop_signal(event).is_set()
            ):
                raise JobFailure("disabled")
            # A pending call may have waited for another admission. Recheck the
            # role and status access before reading inputs or creating any job.
            self._check_role(event, alias)
            guard = getattr(
                self.context.get_llm_tool_manager(), "_check_tool_permission", None
            )
            required = [NAMES[1], NAMES[2]]
            if source:
                required.append(GITHUB)
            if images or files:
                required.append(LIST_INPUTS)
            await self._check_access(turn, turn.runner, guard, *required)
            profiles, search = self._roster(event, turn)
            profile = next((p for p in profiles if p.name.casefold() == alias), None)
            if not profile:
                if (
                    alias in s.profiles
                    and s.profiles[alias].browser
                    and turn.browser_reserved
                ):
                    raise JobFailure("route_denied")
                raise JobFailure("unavailable")
            if files and not profile.developer:
                raise JobFailure("input_role")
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
                profile.restricted or bool((files or images) and event.is_admin()),
                file_ids=files,
                image_ids=images,
                output=output,
                can_share=turn.can_view,
                plugins=keys,
                browser_owner=browser_owner,
                source=source,
                browser_search=bool(profile.browser_search and search),
                native=profile.developer
                and profile.shell == "auto"
                and turn.native
                and run,
                notice=notice,
                dialogue=Dialogue(s, notice) if turn.messaging else None,
            )
            job.bridge = Bridge(self, job, event, profile)
            self.jobs[job.id] = job
            turn.starts[key] = job.id
            task = asyncio.create_task(
                self._execute(event, job, profile, brief, search, grants, turn),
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

    async def _execute(self, event, job, profile, brief, search, grants, turn):
        try:
            async with asyncio.timeout(self.settings["task_timeout"]):
                if job.file_ids or job.image_ids:
                    job.phase = "loading_inputs"
                files = []
                if job.file_ids:
                    files = await inputs.resolve(
                        self, turn, event, job.file_ids, MAX_STORED_BYTES
                    )
                if job.image_ids:
                    media = await inputs.resolve(
                        self,
                        turn,
                        event,
                        job.image_ids,
                        MAX_STORED_BYTES,
                        selected=files,
                    )
                    job.bridge.initial = await job.bridge.attach(media)
                    del media
                visual_review = job.report_only and not job.file_ids and not job.source
                if profile.developer and not visual_review:
                    job.workspace = Workspace(self, job, event)
                    if job.source:
                        job.phase = "importing"
                        await job.workspace.import_source()
                    if job.file_ids:
                        job.manifest = await disk(
                            inputs.seed, job.workspace.project, files
                        )
                        del files
                result, shortened = await work(
                    self, event, job, profile, brief, search, grants
                )
                if job.workspace:
                    if job.report_only and not job.inspected:
                        raise JobFailure(
                            "repo_unread" if job.source else "input_unread"
                        )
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
