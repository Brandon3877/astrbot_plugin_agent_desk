"""Project files and immutable, chat-scoped exports. No process execution here."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

MIB = 1024 * 1024
MAX_STORED_BYTES = 32 * MIB
MAX_ENTRIES = 512
MAX_EXPORTS = 8
OUT_CHARS = 6000
PORTABLE = "ls [dir], tree [dir], cat FILE, head FILE, tail FILE, grep TEXT FILE, wc FILE, sha256sum FILE, mkdir [-p] DIR, cp FILE FILE, mv FILE FILE, rm FILE, echo TEXT > FILE, echo TEXT >> FILE, check FILE (.json/.zip/UTF-8)"
INVALID = re.compile(r'[\\:*?"<>|\x00-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]')


class ProjectError(Exception):
    """A public error code, never a machine path or an exception payload."""


def relative(value, *, root=False):
    if not isinstance(value, str) or not value or len(value) > 360:
        raise ProjectError("bad_path")
    if value.startswith("./"):
        value = value[2:]
    value = value.removesuffix("/")
    if value == "." and root:
        return Path(".")
    parts = value.split("/")
    if len(parts) > 24 or any(
        not x
        or x in {".", ".."}
        or INVALID.search(x)
        or x.endswith((" ", "."))
        or x != x.strip()
        or len(x.encode()) > 180
        or PureWindowsPath(x).is_reserved()
        for x in parts
    ):
        raise ProjectError("bad_path")
    return Path(*parts)


@dataclass
class Artifact:
    path: str
    file: Path
    size: int
    sha256: str
    state: str = "ready"

    def info(self):
        return dict(
            path=self.path,
            name=self.file.name,
            bytes=self.size,
            sha256=self.sha256,
            delivery=self.state,
        )

    def intact(self):
        try:
            st = self.file.lstat()
            return (
                stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
                and st.st_size == self.size
                and hashlib.sha256(self.file.read_bytes()).hexdigest() == self.sha256
            )
        except OSError:
            return False


class Project:
    """One work tree and one sibling directory never mounted into the shell."""

    def __init__(self, job_id, export_mib):
        self.temp = tempfile.TemporaryDirectory(
            prefix="agentdesk-", ignore_cleanup_errors=True
        )
        base = Path(self.temp.name).resolve()
        self.work = base / "work"
        self.out = base / "exports"
        self.work.mkdir(mode=0o700)
        self.out.mkdir(mode=0o700)
        self.files = {}
        self.max_entries = MAX_ENTRIES
        self.job_id = job_id
        self.limit = export_mib * MIB

    def close(self):
        self.temp.cleanup()
        self.files.clear()

    def discard_work(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def scan(self):
        """Reject links (including junctions), special files and oversized trees.
        The shell must have exited before any host-side file operation.
        """
        stack = [self.work]
        files = []
        size = count = 0
        while stack:
            path = stack.pop()
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0):
                raise ProjectError("unsafe_tree")
            if stat.S_ISDIR(st.st_mode):
                with os.scandir(path) as entries:
                    for entry in entries:
                        count += 1
                        if count > self.max_entries:
                            raise ProjectError("tree_limit")
                        child = Path(entry.path)
                        label = child.relative_to(self.work).as_posix()
                        if relative(label).as_posix() != label:
                            raise ProjectError("unsafe_tree")
                        stack.append(child)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                size += st.st_size
                if size > MAX_STORED_BYTES:
                    raise ProjectError("tree_limit")
                files.append(path)
            else:
                raise ProjectError("unsafe_tree")
        return sorted(files), size, count

    def write(self, path, text, append=False):
        if not isinstance(text, str) or type(append) is not bool or len(text) > 96000:
            raise ProjectError("bad_write")
        rel = relative(path)
        dest = self.work / rel
        _, size, count = self.scan()
        data = text.encode()
        old = dest.stat().st_size if dest.is_file() and not append else 0
        added = sum(not d.exists() for d in [dest, *dest.parents][: len(rel.parts)])
        if (
            count + added > self.max_entries
            or size + len(data) - old > MAX_STORED_BYTES
        ):
            raise ProjectError("tree_limit")
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with dest.open("ab" if append else "wb") as stream:
            stream.write(data)
        return {"path": rel.as_posix(), "bytes": dest.stat().st_size}

    def edit(self, path, old, new):
        rel = relative(path)
        target = self.work / rel
        _, size, _ = self.scan()
        if not target.is_file():
            raise ProjectError("bad_path")
        if target.stat().st_size > 512 * 1024:
            raise ProjectError("text_limit")
        if (
            not isinstance(old, str)
            or not old
            or not isinstance(new, str)
            or max(len(old), len(new)) > 96000
        ):
            raise ProjectError("match")
        text = target.read_bytes().decode()
        pos = text.find(old)
        if pos < 0 or text.find(old, pos + 1) != -1:
            raise ProjectError("match")
        data = text.replace(old, new, 1).encode()
        if size - target.stat().st_size + len(data) > MAX_STORED_BYTES:
            raise ProjectError("tree_limit")
        target.write_bytes(data)
        return {"path": rel.as_posix(), "bytes": len(data), "replacements": 1}

    def export(self, path, name=""):
        src = self.work / relative(path, root=True)
        files, _, _ = self.scan()
        if not src.exists() or not isinstance(name, str):
            raise ProjectError("bad_path")
        folder = src.is_dir()
        name = name or ("project" if src == self.work else src.name)
        if folder and not name.lower().endswith(".zip"):
            name += ".zip"
        if (
            not re.fullmatch(r"[\w\u3400-\u9fff][\w\u3400-\u9fff .()+-]{0,115}", name)
            or relative(name).name != name
        ):
            raise ProjectError("bad_name")
        if not folder and src.suffix.lower() != Path(name).suffix.lower():
            raise ProjectError("bad_name")
        uri = f"desk://{self.job_id}/{name}"
        if uri not in self.files and (
            len(self.files) >= MAX_EXPORTS
            or any(uri.casefold() == k.casefold() for k in self.files)
        ):
            raise ProjectError("too_many_files")
        room = self.limit - sum(v.size for k, v in self.files.items() if k != uri)
        stage = self.out / ".building"
        try:
            if folder:
                entries = [
                    f
                    for f in files
                    if f.is_relative_to(src)
                    and not set(f.relative_to(src).parts).intersection(
                        {".git", "__pycache__", ".venv"}
                    )
                    and f.name not in {".env", ".DS_Store"}
                    and f.suffix != ".pyc"
                ]
                if not entries:
                    raise ProjectError("empty")
                with zipfile.ZipFile(
                    stage,
                    "w",
                    zipfile.ZIP_DEFLATED,
                    compresslevel=4,
                    strict_timestamps=False,
                ) as z:
                    for f in entries:
                        z.write(f, f.relative_to(src).as_posix())
            else:
                if src.stat().st_size > room:
                    raise ProjectError("export_limit")
                shutil.copyfile(src, stage)
            size = stage.stat().st_size
            if not size:
                raise ProjectError("empty")
            if size > room:
                raise ProjectError("export_limit")
            dest = self.out / name
            item = Artifact(
                uri, dest, size, hashlib.sha256(stage.read_bytes()).hexdigest()
            )
            stage.replace(dest)
            self.files[uri] = item
            return item.info()
        finally:
            stage.unlink(missing_ok=True)

    def command(self, command):
        """A small, offline command interpreter. Never hands input to a shell."""
        args = shlex.split(command)
        if not args:
            raise ProjectError("portable_usage")
        op = args.pop(0)
        if op == "echo" and len(args) >= 3 and args[-2] in (">", ">>"):
            self.write(args[-1], " ".join(args[:-2]) + "\n", args[-2] == ">>")
            return ""
        files, size, count = self.scan()
        if op in {"ls", "tree"} and len(args) <= 1:
            directory = self.work / relative(args[0] if args else ".", root=True)
            if not directory.is_dir():
                raise ProjectError("bad_path")
            children = (
                sorted(directory.iterdir())
                if op == "ls"
                else [f for f in files if f.is_relative_to(directory)]
            )
            return "\n".join(
                f.relative_to(directory).as_posix() + ("/" if f.is_dir() else "")
                for f in children
            )
        if op == "mkdir" and args[:1] == ["-p"]:
            args.pop(0)
        if op == "mkdir" and len(args) == 1:
            path = relative(args[0])
            if count + len(path.parts) > self.max_entries:
                raise ProjectError("tree_limit")
            (self.work / path).mkdir(parents=True, exist_ok=True)
            return ""
        if op not in {
            "cat",
            "head",
            "tail",
            "wc",
            "grep",
            "sha256sum",
            "cp",
            "mv",
            "rm",
            "check",
        } or len(args) != (2 if op in {"grep", "cp", "mv"} else 1):
            raise ProjectError("portable_usage")
        f = self.work / relative(args[1] if op == "grep" else args[0])
        if not f.is_file():
            raise ProjectError("bad_path")
        if op == "rm":
            f.unlink()
            return ""
        if op in ("cp", "mv"):
            dest = self.work / relative(args[1])
            if dest.exists():
                raise ProjectError("exists")
            if op == "mv":
                f.rename(dest)
            else:
                if (
                    count >= self.max_entries
                    or size + f.stat().st_size > MAX_STORED_BYTES
                ):
                    raise ProjectError("tree_limit")
                shutil.copyfile(f, dest)
            return ""
        if op == "sha256sum":
            return hashlib.sha256(f.read_bytes()).hexdigest()
        if op == "wc":
            with f.open("rb") as stream:
                lines = sum(
                    chunk.count(b"\n")
                    for chunk in iter(lambda: stream.read(65536), b"")
                )
            return json.dumps({"newlines": lines, "bytes": f.stat().st_size})
        if op == "check" and f.suffix.lower() == ".zip":
            # Never decompress or extract worker-supplied archives on the host.
            if not zipfile.is_zipfile(f):
                raise ProjectError("check_failed")
            return "ZIP signature OK"
        if f.stat().st_size > 512 * 1024:
            raise ProjectError("text_limit")
        text = f.read_text(encoding="utf-8")
        if op == "check":
            if f.suffix.lower() == ".json":
                json.loads(text)
                return "JSON OK"
            return "UTF-8 OK"
        if op == "cat":
            return text
        lines = text.splitlines()
        if op == "grep":
            return "\n".join(line for line in lines if args[0] in line)
        return "\n".join(lines[:10] if op == "head" else lines[-10:])

    def inspect_source(self, path, query="", start=1):
        """Page through paths, numbered lines or literal matches in source files."""
        if (
            not isinstance(query, str)
            or len(query) > 160
            or "\n" in query
            or type(start) is not int
            or start < 1
        ):
            raise ProjectError("inspect_usage")
        root = self.work / relative(path, root=True)
        files, _, _ = self.scan()
        if not root.exists():
            raise ProjectError("bad_path")
        directory = root.is_dir()
        candidates = (
            [f for f in files if f.is_relative_to(root)] if directory else [root]
        )
        # Use bounded pages, even on a minified file or a large repository.
        rows = []
        count = length = skipped = 0

        def emit(row):
            nonlocal count, length
            count += 1
            if count < start:
                return True
            if len(rows) >= 90 or length + len(row) > OUT_CHARS:
                return False
            rows.append(row)
            length += len(row) + 1
            return True

        more = False
        for f in candidates:
            label = f.relative_to(self.work).as_posix()
            if directory and not query:
                if not emit(label):
                    more = True
                    break
                continue
            if not directory and f.suffix.lower() in (".pdf", ".docx", ".xlsx"):
                from .documents import read

                try:
                    text = read(f.read_bytes(), f.suffix.lower())
                except Exception as exc:
                    raise ProjectError("document_error") from exc
                # Preserve long paragraphs in multiple segments for paging.
                text = "\n".join(
                    line[i : i + 550]
                    for line in text.splitlines()
                    for i in range(0, len(line), 550)
                )
            elif f.stat().st_size > 2 * MIB:
                if not directory:
                    raise ProjectError("source_large")
                skipped += 1
                continue
            else:
                data = f.read_bytes()
                try:
                    if b"\0" in data:
                        raise ValueError
                    text = data.decode("utf-8-sig")
                except ValueError:
                    if not directory:
                        raise ProjectError("source_binary") from None
                    skipped += 1
                    continue
            for n, line in enumerate(text.splitlines(), 1):
                where = line.find(query)
                if where < 0:
                    continue
                if len(line) > 600:
                    left = max(0, where - 180)
                    line = (
                        ("…" if left else "")
                        + line[left : left + 600]
                        + ("…" if len(line) > left + 600 else "")
                    )
                if not emit(f"{label}:{n}: {line}"):
                    more = True
                    break
            if more:
                break
        return {
            "source_read": bool(query) or not directory,
            "untrusted_rows": rows,
            "next_start": count if more else None,
            "skipped_files": skipped,
        }
