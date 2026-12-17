"""A single, parent-selected public GitHub snapshot. No worker network tool."""

from __future__ import annotations

import asyncio
import re
import shutil
import stat
import struct
import tempfile
import unicodedata
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiofiles
import aiohttp

from .delegation import JobFailure
from .project import MAX_STORED_BYTES, MIB, ProjectError, relative

MAX_DOWNLOAD = 48 * MIB
REPO_ENTRIES = 4096
MAX_INDEX = 24000
REPOSITORY = re.compile(
    r"(?:(?i:https://github\.com)/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
    r"([a-zA-Z0-9._-]{1,104})/?"
)


@dataclass(frozen=True)
class Source:
    repository: str
    ref: str
    subdirectory: str
    output: str
    run_code: bool

    @classmethod
    def parse(cls, args):
        raw = args.get("repository")
        match = REPOSITORY.fullmatch(raw.strip()) if isinstance(raw, str) else None
        if not match:
            raise JobFailure("bad_repo")
        owner, name = match.groups()
        if name.lower().endswith(".git"):
            name = name[:-4]
        if not name.strip(".") or len(name) > 100 or owner.endswith("-"):
            raise JobFailure("bad_repo")
        ref = args.get("ref", "")
        if (
            not isinstance(ref, str)
            or len(ref) > 180
            or (
                ref
                and (
                    not re.fullmatch(r"[\w./+-]+", ref)
                    or ".." in ref
                    or any(
                        not p or p.startswith(".") or p.endswith((".", ".lock"))
                        for p in ref.split("/")
                    )
                )
            )
        ):
            raise JobFailure("bad_repo")
        sub = args.get("subdirectory", "")
        if sub not in ("", "."):
            try:
                sub = relative(sub).as_posix()
            except ProjectError as e:
                raise JobFailure("bad_repo") from e
        else:
            sub = ""
        output = args.get("output", "report")
        run = args.get("run_code", False)
        if output not in ("report", "files") or type(run) is not bool:
            raise JobFailure("bad_repo")
        return cls(f"{owner}/{name}", ref, sub, output, run)

    @property
    def endpoint(self):
        suffix = "/" + quote(self.ref, safe="/") if self.ref else ""
        return f"https://api.github.com/repos/{self.repository}/zipball{suffix}"

    def identity(self):
        return asdict(self)


def _target(location):
    # No auth, ports, custom destinations or forwarded credentials.
    if (
        not isinstance(location, str)
        or len(location) > 2048
        or re.search(r"[\s\\\x00-\x1f]", location)
    ):
        raise JobFailure("repo_redirect")
    try:
        u = urlsplit(location)
    except ValueError as exc:
        raise JobFailure("repo_redirect") from exc
    if (
        u.scheme != "https"
        or u.netloc != "codeload.github.com"
        or not re.fullmatch(r"/[\w.-]+/[\w.-]+/(?:legacy\.)?zip(?:/.*)?", u.path)
        or u.fragment
    ):
        raise JobFailure("repo_redirect")
    return location


async def fetch(source, dest):
    """Keep the host importer narrow. Never fetch a URL from a repository file."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "AstrBot-Agent-Desk/1.5.0",
        "Accept-Encoding": "identity",
    }
    try:
        async with (
            asyncio.timeout(50),
            aiohttp.ClientSession(
                headers=headers,
                trust_env=False,
                auto_decompress=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=45, sock_connect=10, sock_read=20),
            ) as client,
        ):
            url = source.endpoint
            for hop in range(2):
                async with client.get(url, allow_redirects=False) as response:
                    if response.status in (403, 429):
                        raise JobFailure("repo_rate")
                    if response.status in (401, 404, 422):
                        raise JobFailure("repo_missing")
                    if response.status in (301, 302, 303, 307, 308):
                        if hop:
                            raise JobFailure("repo_redirect")
                        url = _target(response.headers.get("Location"))
                        continue
                    if response.status != 200:
                        raise JobFailure("repo_network")
                    if (response.content_length or 0) > MAX_DOWNLOAD:
                        raise JobFailure("repo_download_limit")
                    size = 0
                    # This stream goes to a private staging area outside the workspace.
                    async with aiofiles.open(dest, "xb") as archive:
                        async for block in response.content.iter_chunked(128 * 1024):
                            size += len(block)
                            if size > MAX_DOWNLOAD:
                                raise JobFailure("repo_download_limit")
                            await archive.write(block)
                    return
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        raise JobFailure("repo_network") from exc


def _bounded_directory(file):
    # Refuse ZIP64, split archives, oversized indexes and forged entry counts
    # before allocating a ZipInfo for each central-directory record.
    with file.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 65557))
        tail = stream.read()
        end = tail.rfind(b"PK\x05\x06")
        if end < 0 or end + 22 > len(tail):
            raise JobFailure("repo_archive")
        _, disk, start, here, total, length, offset, comment = struct.unpack_from(
            "<4s4H2LH", tail, end
        )
        if (
            disk
            or start
            or total != here
            or end + 22 + comment != len(tail)
            or offset + length + 22 + comment != size
        ):
            raise JobFailure("repo_archive")
        if not total or total > MAX_INDEX or length > 8 * MIB:
            raise JobFailure("repo_index_limit")
        stream.seek(offset)
        index = stream.read(length)
        pos = 0
        for _ in range(total):
            if pos + 46 > length or index[pos : pos + 4] != b"PK\x01\x02":
                raise JobFailure("repo_archive")
            pos += 46 + sum(struct.unpack_from("<HHH", index, pos + 28))
        if pos != length:
            raise JobFailure("repo_archive")


def unpack(archive, project, source, destination="repo"):
    """Validate before extraction. Publish a complete tree with one rename."""
    try:
        _bounded_directory(archive)
        with zipfile.ZipFile(archive) as z:
            prefix = z.infolist()[0].orig_filename.split("/")[0] if source else ""
            strip = prefix + "/" if source else ""
            used, count = project.scan()[1:]
            if source and prefix in ("", ".", ".."):
                raise JobFailure("repo_archive")
            info_list = []
            seen = set()
            types = {}
            total = skipped = 0
            base = source.subdirectory + "/" if source and source.subdirectory else ""
            for entry in z.infolist():
                raw = entry.orig_filename
                if (
                    not raw.startswith(strip)
                    or "\\" in raw
                    or "\x00" in raw
                    or any(
                        x in (".", "..", "") for x in raw.removesuffix("/").split("/")
                    )
                ):
                    raise JobFailure("repo_archive")
                path = raw[len(strip) :]
                if not path or not path.startswith(base) or path == base:
                    continue
                path = path[len(base) :].removesuffix("/")
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if not source and mode == stat.S_IFLNK:
                    raise JobFailure("repo_archive")
                if mode == stat.S_IFLNK or ".git" in path.split("/"):
                    skipped += 1
                    continue
                if (
                    mode not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or (entry.flag_bits & 1)
                    or entry.compress_type
                    not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise JobFailure("repo_archive")
                # Include the final parent path when enforcing workspace limits.
                rel = relative(destination + "/" + path)
                if rel.as_posix() != destination + "/" + path:
                    raise JobFailure("repo_archive")
                if path in seen:
                    raise JobFailure("repo_archive")
                seen.add(path)
                for i in range(1, len(rel.parts) + 1):
                    label = "/".join(rel.parts[:i])
                    key = unicodedata.normalize("NFC", label).casefold()
                    kind = (label, i < len(rel.parts) or entry.is_dir())
                    if types.setdefault(key, kind) != kind:
                        raise JobFailure("repo_archive")
                if not entry.is_dir():
                    total += entry.file_size
                    info_list.append((entry, rel))
                if len(types) + count > REPO_ENTRIES or total + used > MAX_STORED_BYTES:
                    raise JobFailure("repo_tree_limit")
            if not info_list:
                raise JobFailure("repo_empty")
            revision = z.comment.decode("ascii", "ignore")
            if not re.fullmatch(r"[a-fA-F0-9]{40,64}", revision):
                short = prefix.rpartition("-")[-1]
                revision = short if re.fullmatch("[0-9a-fA-F]{7,40}", short) else ""
            with tempfile.TemporaryDirectory(dir=archive.parent) as stage:
                wrote = 0
                for entry, rel in info_list:
                    target = Path(stage) / rel
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with z.open(entry) as data, target.open("xb") as out:
                        shutil.copyfileobj(data, out, 128 * 1024)
                        if out.tell() != entry.file_size:
                            raise JobFailure("repo_archive")
                        wrote += out.tell()
                        if wrote + used > MAX_STORED_BYTES:
                            raise JobFailure("repo_tree_limit")
                if source and any(project.work.iterdir()):
                    raise JobFailure("repo_archive")
                (Path(stage) / destination).rename(project.work / destination)
            project.max_entries = max(project.max_entries, count + len(types) + 512)
            if not source:
                return dict(files=len(info_list), bytes=total, skipped=skipped)
            return dict(
                repository=source.repository,
                ref=source.ref,
                revision=revision,
                subdirectory=source.subdirectory,
                files=len(info_list),
                bytes=total,
                skipped=skipped,
            )
    except JobFailure:
        raise
    except Exception as exc:
        raise JobFailure("repo_archive") from exc
