"""Bounded, short-lived inputs. Only the parent can resolve a capability."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from astrbot.api.event import filter
from astrbot.api.message_components import File, Image, Reply
from astrbot.core.utils.media_utils import file_uri_to_path
from mcp.types import ImageContent

from .delegation import JobFailure
from .github import REPO_ENTRIES, unpack
from .policy import digest
from .project import MAX_STORED_BYTES, MIB, ProjectError, relative
from .workspace import disk

READ = "astrbot_file_read_tool"
IMAGE_MAX = 12 * MIB
STORAGE = 128 * MIB
CAPACITY = 256
PER_SCOPE = 48


def scope_for(event, cid):
    user = digest(event.get_platform_name(), event.get_sender_id())
    return user, digest(
        user,
        event.get_platform_id(),
        event.get_self_id(),
        event.unified_msg_origin,
        str(cid or ""),
    )


def parts(event):
    return getattr(getattr(event, "message_obj", None), "message", None) or []


class StandaloneFile(filter.CustomFilter):
    def filter(self, event, cfg):
        # Group uploads commonly arrive separately. Do not request an LLM reply.
        return any(isinstance(x, File) for x in parts(event))


def ids(args, name, cap):
    values = args.get(name, [])
    if (
        not isinstance(values, list)
        or len(values) > cap
        or any(not isinstance(i, str) or not 0 < len(i) <= 420 for i in values)
        or len(set(values)) != len(values)
    ):
        raise JobFailure("input_ids")
    return tuple(values)


def read_regular(path, limit, root=None):
    # A workspace selector is resolved one component at a time, without following links.
    folder = None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        if root is not None:
            if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
                raise JobFailure("input_missing")
            folder = os.open(root, flags | os.O_DIRECTORY)
            for part in path.parts[:-1]:
                next_dir = os.open(part, flags | os.O_DIRECTORY, dir_fd=folder)
                os.close(folder)
                folder = next_dir
            path = path.name
        elif not path.is_absolute() or path.is_symlink():
            raise JobFailure("input_missing")
        fd = os.open(path, flags, dir_fd=folder)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise JobFailure("input_missing")
            if st.st_size > limit:
                raise JobFailure("input_size")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
            if len(data) > limit:
                raise JobFailure("input_size")
            return data
        finally:
            os.close(fd)
    finally:
        if folder is not None:
            os.close(folder)


def public_ip(host):
    ip = ipaddress.ip_address(host)
    if not ip.is_global or ip.is_multicast:
        raise JobFailure("input_missing")


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        found = await super().resolve(*args, **kwargs)
        for addr in found:
            public_ip(addr["host"])
        return found


async def fetch_attachment(url, limit):
    # No model URL, ambient credentials, redirects to private networks or decompression.
    from yarl import URL

    resolver = PublicResolver()
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=resolver),
            timeout=aiohttp.ClientTimeout(total=25),
            auto_decompress=False,
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with asyncio.timeout(30):
                for _ in range(4):
                    target = URL(url)
                    host = target.host
                    if (
                        not host
                        or target.scheme not in ("http", "https")
                        or target.user is not None
                        or "%" in host
                    ):
                        break
                    if aiohttp.helpers.is_ip_address(host):
                        public_ip(host)
                    async with session.get(
                        target,
                        allow_redirects=False,
                        headers={"Accept-Encoding": "identity"},
                    ) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            url = target.join(URL(resp.headers["Location"]))
                            continue
                        if resp.status != 200:
                            break
                        if (resp.content_length or 0) > limit:
                            raise JobFailure("input_size")
                        data = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            if len(data) + len(chunk) > limit:
                                raise JobFailure("input_size")
                            data.extend(chunk)
                        return bytes(data)
    finally:
        await resolver.close()
    raise JobFailure("input_missing")


def decode(value, limit):
    if len(value) > 4 * ((limit + 2) // 3):
        raise JobFailure("input_size")
    data = base64.b64decode(value, validate=True)
    if len(data) > limit:
        raise JobFailure("input_size")
    return data


def label(name, default):
    value = (name or "").replace("\\", "/").split("/")[-1].strip()
    try:
        return relative(value).name
    except ProjectError:
        return default


@dataclass
class Asset:
    id: str
    scope: str
    origin: str
    name: str
    image: bool
    restricted: bool
    created: float
    data: bytes | None = None
    remote: str = ""
    error: str = ""

    def info(self):
        item = dict(
            id=self.id,
            origin=self.origin,
            name=self.name,
            kind="image" if self.image else "file",
        )
        if self.data is not None:
            item["bytes"] = len(self.data)
        if self.error:
            item["unavailable"] = self.error
        return item

    async def load(self):
        if self.error:
            raise JobFailure(self.error)
        if self.data is not None:
            return self.data
        try:
            return await fetch_attachment(
                self.remote, IMAGE_MAX if self.image else MAX_STORED_BYTES
            )
        except JobFailure:
            raise
        except Exception as exc:
            raise JobFailure("input_missing") from exc


class Shelf:
    def __init__(self):
        self.items = {}

    def expire(self, before):
        for key, a in list(self.items.items()):
            if a.created <= before:
                self.items.pop(key)

    def put(
        self, scope, origin, name, image, restricted, *, data=None, remote="", error=""
    ):
        a = Asset(
            "att_" + secrets.token_hex(10),
            scope,
            origin,
            name,
            image,
            restricted,
            time.monotonic(),
            data,
            remote,
            error,
        )
        same = [k for k, v in self.items.items() if v.scope == scope]
        if len(same) >= PER_SCOPE:
            self.items.pop(same[0])
        size = sum(len(v.data or b"") for v in self.items.values()) + len(data or b"")
        while self.items and (size > STORAGE or len(self.items) >= CAPACITY):
            size -= len(self.items.pop(next(iter(self.items))).data or b"")
        self.items[a.id] = a
        return a

    def capture(self, scope, content, admin):
        for part in content[:24]:
            if isinstance(part, ImageContent):
                try:
                    data = decode(part.data, IMAGE_MAX)
                    self.put(scope, "tool", "tool-image", True, admin, data=data)
                except (ValueError, JobFailure):
                    continue

    async def receive(self, scope, event, req=None):
        # Adopt a file-only upload that arrived just before AstrBot created
        # the sender's first conversation. It can bind to only one conversation.
        pending = "pending:" + scope_for(event, None)[1]
        if req:
            for asset in self.items.values():
                if asset.scope == pending and time.monotonic() - asset.created <= 180:
                    asset.scope = scope
        previous = event.get_extra("astrbot_plugin_agent_desk:files") or {}
        media = []
        for obj in parts(event):
            if isinstance(obj, (File, Image)):
                media.append((obj, "message"))
            elif isinstance(obj, Reply):
                media.extend(
                    (x, "quote")
                    for x in (obj.chain or [])
                    if isinstance(x, (File, Image))
                )
        if req and not any(isinstance(x, Image) for x, _ in media):
            media.extend(
                (Image(file=x), "message")
                for x in (req.image_urls or [])
                if isinstance(x, str)
            )
        prepared = list(getattr(req, "image_urls", None) or [])
        if len(prepared) != sum(isinstance(x, Image) for x, _ in media):
            prepared = []
        result = []
        for i, (obj, origin) in enumerate(media[:16], 1):
            if not req and (origin != "message" or not isinstance(obj, File)):
                continue
            stored = self.items.get(previous.get(id(obj)))
            if (
                stored
                and stored.scope == scope
                and (not stored.restricted or event.is_admin())
            ):
                result.append(stored.id)
                continue
            image = isinstance(obj, Image)
            name = f"image-{i}" if image else label(obj.name, f"file-{i}")
            limit = IMAGE_MAX if image else MAX_STORED_BYTES
            params = {}
            try:
                ref = (obj.file or obj.path) if image else obj.file_
                ref = ref or ""
                if image and prepared:
                    processed = prepared.pop(0)
                    if isinstance(processed, str) and (
                        os.path.isabs(processed)
                        or processed.startswith(("data:image/", "file://", "base64://"))
                    ):
                        ref = processed
                if ref.startswith(("base64://", "data:image/")):
                    raw = (
                        ref[9:] if ref.startswith("base64://") else ref.split(",", 1)[1]
                    )
                    params["data"] = await disk(decode, raw, limit)
                elif ref.startswith(("http://", "https://")):
                    params["remote"] = ref
                elif ref.startswith("file://") or os.path.isabs(ref):
                    path = Path(
                        file_uri_to_path(ref) if ref.startswith("file://") else ref
                    )
                    params["data"] = await disk(read_regular, path, limit)
                elif obj.url and obj.url.startswith(("http://", "https://")):
                    params["remote"] = obj.url
                else:
                    raise JobFailure("input_missing")
                if len(params.get("remote", "")) > 16384:
                    raise JobFailure("input_missing")
            except Exception as exc:
                params = {
                    "error": str(exc)
                    if isinstance(exc, JobFailure)
                    else "input_missing"
                }
            a = self.put(scope, origin, name, image, event.is_admin(), **params)
            result.append(a.id)
            if isinstance(obj, File) and origin == "message":
                previous[id(obj)] = a.id
        event.set_extra("astrbot_plugin_agent_desk:files", previous)
        return tuple(result)


async def local_root(desk, turn, guard):
    if (
        not desk.settings.local_inputs
        or not turn.runner
        or os.open not in os.supports_dir_fd
        or not hasattr(os, "O_NOFOLLOW")
    ):
        return None
    from astrbot.core.tools.computer_tools.util import (
        check_local_file_permission,
        is_local_runtime,
        workspace_root_for_context,
    )

    tool = turn.request.func_tool.get_tool(READ)
    if (
        tool
        and tool.active
        and is_local_runtime(turn.runner)
        and not check_local_file_permission(turn.runner)
        and not (guard and await guard(READ, turn.runner))
    ):
        return await workspace_root_for_context(turn.runner)
    return None


def allowed(desk, turn, event):
    for a in reversed(list(desk.shelf.items.values())):
        if a.scope == turn.scope and (not a.restricted or event.is_admin()):
            yield a
    for j in reversed(list(desk.jobs.values())):
        if not desk._visible(j, turn, event):
            continue
        if j.state in ("running", "completed"):
            yield from j.shared.values()
        if j.state == "completed" and j.project:
            yield from j.project.files.values()


async def resolve(desk, turn, event, keys, limit, *, selected=()):
    from .project import Artifact

    valid = {
        item.id if isinstance(item, Asset) else item.path: item
        for item in allowed(desk, turn, event)
    }
    # A reference selected for both visual inspection and file processing must
    # use the same snapshot, even if the adapter URL is single-use.
    snapshots = {k: (name, data) for k, name, data in selected}
    files = []
    try:
        for key in keys:
            obj = valid.get(key)
            if key in snapshots:
                name, data = snapshots[key]
            elif isinstance(obj, Asset):
                name = obj.name
                data = await obj.load()
            elif isinstance(obj, Artifact):
                job = desk.jobs.get(key.split("/")[2])
                if not job or job.retired:
                    raise JobFailure("input_missing")
                job.sending += 1
                try:
                    if not await disk(obj.intact):
                        raise JobFailure("input_missing")
                    data = await disk(read_regular, obj.file, limit)
                    name = obj.file.name
                finally:
                    job.sending -= 1
                    if job.retired:
                        job.release()
            elif key.startswith("workspace:"):
                guard = getattr(
                    desk.context.get_llm_tool_manager(), "_check_tool_permission", None
                )
                root = await local_root(desk, turn, guard)
                if not root:
                    raise JobFailure("input_missing")
                path = relative(key.removeprefix("workspace:"))
                data = await disk(read_regular, path, limit, root)
                name = path.name
            else:
                raise JobFailure("input_missing")
            limit -= len(data)
            if limit < 0:
                raise JobFailure("input_size")
            files.append((key, name, data))
    except JobFailure:
        raise
    except Exception as exc:
        raise JobFailure("input_missing") from exc
    return files


def seed(project, files):
    manifest = []
    try:
        _, total, count = project.scan()
        project.max_entries = REPO_ENTRIES
        for i, (_, name, data) in enumerate(files, 1):
            folder = f"inputs/{i:02d}"
            if total + len(data) > MAX_STORED_BYTES:
                raise JobFailure("input_size")
            rel = relative(f"{folder}/original/{name}")
            dest = project.work / rel
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with dest.open("xb") as f:
                f.write(data)
            record = dict(path=rel.as_posix(), bytes=len(data))
            if name.lower().endswith(".zip"):
                record["directory"] = folder + "/extracted"
                try:
                    record["archive"] = unpack(dest, project, None, record["directory"])
                except JobFailure as exc:
                    raise JobFailure("input_zip") from exc
            manifest.append(record)
            _, total, count = project.scan()
            if count > REPO_ENTRIES:
                raise JobFailure("input_size")
        project.max_entries = count + 512
        return manifest
    except JobFailure:
        raise
    except (ProjectError, OSError, ValueError) as exc:
        raise JobFailure("input_size") from exc
