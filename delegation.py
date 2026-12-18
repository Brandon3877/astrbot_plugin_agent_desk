"""Per-request grants for AstrBot 4.29.4 plugin tools."""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from astrbot.api import FunctionTool
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool
from astrbot.core.star.star_handler import star_map
from mcp.types import CallToolResult

from .language import msg
from .policy import BROWSER, clean


class JobFailure(Exception):
    pass


def still_visible(toolset, original):
    """AstrBot's skills_like runner swaps authorized objects for name-only schemas."""
    current = toolset.get_tool(original.name) if toolset else None
    if current is original:
        return original.active
    return (
        type(current) is FunctionTool
        and current.active
        and current.handler is None
        and not current.handler_module_path
        and current.description == original.description
        and current.parameters == {"type": "object", "properties": {}}
    )


@dataclass(frozen=True)
class Grant:
    plugin: str
    instance: Any
    raw: Any
    source: Any

    def valid(self, desk, event, turn=None):
        """A saved capability cannot follow a plugin reload or tool replacement."""
        meta = owner(desk.context, event, self.raw)
        return (
            meta is not None
            and meta.name == self.plugin
            and meta.star_cls is self.instance
            and self.source.active
            and (
                turn is None
                or (self.plugin == BROWSER and turn.browser_reserved)
                or still_visible(turn.request.func_tool, self.source)
            )
        )


def owner(ctx, event, raw):
    if (
        not isinstance(raw, FunctionTool)
        or isinstance(raw, (HandoffTool, MCPTool))
        or raw.is_background_task
        or not raw.active
        or raw.name.startswith(("desk_", "transfer_to_"))
        or ctx.get_llm_tool_manager().get_func(raw.name) is not raw
    ):
        return None
    meta = star_map.get(raw.handler_module_path)
    if (
        meta is None
        or meta.reserved
        or not meta.activated
        or meta.star_cls is None
        or not meta.name
        or meta.name == "astrbot_plugin_agent_desk"
        or ctx.get_registered_star(meta.name) is not meta
        or (event.plugins_name is not None and meta.name not in event.plugins_name)
    ):
        return None
    if meta.name == BROWSER and not (
        raw.name.startswith("bk_")
        and getattr(raw, "plugin", None) is meta.star_cls
        and all(
            hasattr(meta.star_cls, key)
            for key in ("owner", "backend", "prompt", "run_begin", "run_done")
        )
    ):
        return None
    return meta


async def snapshot(desk, event, tools):
    """Only take tools already selected by the persona and session."""
    wanted = {
        plugin
        for p in desk.settings.profiles.values()
        if not p.restricted or event.is_admin()
        for plugin in p.plugins
    }
    grants = {}
    if not wanted:
        return grants
    probe = SimpleNamespace(context=SimpleNamespace(event=event))
    manager = desk.context.get_llm_tool_manager()
    for source in tools.tools:
        raw = source._wrapped if isinstance(source, _PermissionGuardedTool) else source
        meta = owner(desk.context, event, raw)
        if (
            not meta
            or meta.name not in wanted
            or not source.active
            or await manager._check_tool_permission(raw.name, probe)
        ):
            continue
        if meta.name == BROWSER:
            try:
                meta.star_cls.owner(event)
            except ValueError:
                continue
        grants.setdefault(meta.name, []).append(
            Grant(meta.name, meta.star_cls, raw, source)
        )
    return grants


def choices(desk, event, turn, p):
    available = {}
    provider = desk.context.get_provider_by_id(p.provider)
    modes = provider.provider_config.get("modalities") if provider else None
    if not provider or (modes and "tool_use" not in modes):
        return available
    for key in p.plugins:
        items = [
            g
            for g in turn.grants.get(key, [])
            if (not p.tools or g.raw.name in p.tools) and g.valid(desk, event, turn)
        ]
        if items:
            available[key] = items
    return available


def selected(args):
    keys = args.get("plugins", [])
    if not isinstance(keys, list) or any(not clean(key) for key in keys):
        raise JobFailure("plugins")
    return tuple(sorted({key.strip() for key in keys}))


async def authorize(desk, event, turn, p, keys):
    options = choices(desk, event, turn, p)
    if (p.browser and BROWSER not in keys) or not set(keys).issubset(options):
        raise JobFailure("plugins")
    grants = [g for key in keys for g in options[key]]
    mgr = desk.context.get_llm_tool_manager()
    for g in grants:
        if await mgr._check_tool_permission(g.raw.name, turn.runner):
            raise JobFailure("plugins")
    return grants


def browser_surface(desk, event, tools):
    """Identify the persona's BrowserKit tools for routing, without issuing grants."""
    names = set()
    plugin = None
    for tool in tools.tools:
        if not tool.active or not tool.name.startswith("bk_"):
            continue
        raw = tool._wrapped if isinstance(tool, _PermissionGuardedTool) else tool
        meta = owner(desk.context, event, raw)
        if meta and meta.name == BROWSER:
            plugin = meta.star_cls
            names.add(raw.name)
    return plugin, names


def reserve_browser(turn, plugin):
    """Reserve the route even when this sender has no BrowserKit grants."""
    from astrbot.core.agent.tool import ToolSet

    request = turn.request

    def belongs(t):
        raw = t._wrapped if isinstance(t, _PermissionGuardedTool) else t
        return getattr(raw, "plugin", None) is plugin and raw.name.startswith("bk_")

    request.func_tool = ToolSet([t for t in request.func_tool.tools if not belongs(t)])
    turn.browser_reserved = True


def browser_for(grants):
    return next((g.instance for g in grants if g.plugin == BROWSER), None)


def worker_event(parent, brief):
    # Keep the platform adapter and sender for plugin permissions / BrowserKit.
    # Avoid sharing message contents, main runner references or result slots.
    child = copy(parent)
    child._extras = {}
    child._result = None
    child.session = copy(parent.session)
    child.plugins_name = copy(parent.plugins_name)
    child.message_str = brief
    child.message_obj = copy(parent.message_obj)
    child.message_obj.message_str = brief
    child.message_obj.message = []
    child.message_obj.raw_message = None
    return child


@asynccontextmanager
async def worker_run(parent, brief, bk):
    child = worker_event(parent, brief)
    if not bk:
        yield child
        return
    # A new generation means the owner closed the session after this request.
    session = bk.backend.session(bk.owner(parent))
    order = parent.get_extra(
        "agentdesk_browser_order",
        parent.get_extra("browserkit_run_order", session.controller_order),
    )
    if (
        parent.get_extra("agent_stop_requested")
        or parent.get_extra("browserkit_generation", session.control_generation)
        != session.control_generation
        or order < session.controller_order
        or parent.get_extra("browserkit_claimed")
    ):
        raise JobFailure("browser_stopped")
    await bk.run_begin(child, None)
    try:
        yield child
        if child.get_extra("agent_stop_requested"):
            raise JobFailure("browser_stopped")
    finally:
        if child.get_extra("browserkit_claimed"):
            # A follow-up in this same parent turn can continue its own tab.
            # A newer controller or a close still invalidates that turn.
            parent.set_extra(
                "agentdesk_browser_order", child.get_extra("browserkit_run_order")
            )
        await bk.run_done(child, None, None)


@dataclass
class DelegatedTool(FunctionTool):
    desk: Any = field(default=None, repr=False)
    job: Any = field(default=None, repr=False)
    grant: Any = field(default=None, repr=False)
    parent: Any = field(default=None, repr=False)

    async def call(self, context, **kwargs):
        s = self.desk.settings
        job = self.job
        g = self.grant
        event = context.context.event
        if (
            job.state != "running"
            or self.desk.closed
            or self.parent.get_extra("agent_stop_requested")
            or event.get_extra("agent_stop_requested")
            or (job.restricted and not self.parent.is_admin())
            or not g.valid(self.desk, self.parent)
        ):
            return msg(s, "plugins")
        manager = self.desk.context.get_llm_tool_manager()
        # The original request may have finished or switched to light schemas.
        # Check the live identity and registration before every action.
        event.role = self.parent.role
        if await manager._check_tool_permission(self.name, context) or not g.valid(
            self.desk, self.parent
        ):
            return msg(s, "plugins")
        if job.dialogue and job.dialogue.redirect:
            return msg(s, "redirect")
        job.calls += 1
        job.phase = "using_tool"
        try:
            # Reapply AstrBot's native guard even for raw persona-whitelisted tools.
            gate = _PermissionGuardedTool(g.raw, manager)
            if g.raw.handler is not None:
                properties = self.parameters.get("properties", {})
                kwargs = {k: v for k, v in kwargs.items() if k in properties}
            result = await gate.call(context, **kwargs)
            if isinstance(result, CallToolResult):
                if g.plugin == BROWSER and not result.isError:
                    job.observed = True
                if job.bridge:
                    return await job.bridge.capture(result)
                return result
            if result is None:
                return msg(s, "no_output")
            return str(result)
        except Exception:  # noqa: BLE001 - do not forward adapter exceptions or secrets
            return msg(s, "tool_failed")
        finally:
            job.phase = "reading"


def delegate_tools(desk, parent, job, grants):
    # The same approved set can arrive in different persona or plugin load orders.
    return [
        DelegatedTool(
            name=g.raw.name,
            description=g.raw.description,
            parameters=deepcopy(g.raw.parameters),
            desk=desk,
            parent=parent,
            job=job,
            grant=g,
        )
        for g in sorted(grants, key=lambda g: (g.plugin, g.raw.name))
    ]
