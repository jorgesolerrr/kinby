"""The hub's library: the skills and MCP servers it keeps, beside the factories it serves."""

from __future__ import annotations

import asyncio
import shutil
import threading
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import MappingProxyType

from pydantic import TypeAdapter

from kinby.contracts import (
    ConfigActor,
    ConfigFile,
    FactoryListCommand,
    FileHash,
    GitCommit,
    GitSource,
    InstancePicksResult,
    LibraryEntry,
    LibraryGitAddCommand,
    LibraryGitAddResult,
    LibraryGitPreviewCommand,
    LibraryGitPreviewResult,
    LibraryKind,
    LibraryListCommand,
    LibraryListResult,
    LibraryMcpServerDeleteCommand,
    LibraryMcpServerReadCommand,
    LibraryMcpServerWriteCommand,
    LibrarySkillCheckCommand,
    LibrarySkillCheckResult,
    LibrarySkillDeleteCommand,
    LibrarySkillFileReadCommand,
    LibrarySkillMoveCommand,
    LibrarySkillReadCommand,
    LibrarySkillWriteCommand,
    LibrarySource,
    McpServer,
    McpServerChoice,
    McpServerName,
    McpServerPick,
    McpServerResult,
    NewerVersion,
    PickState,
    PreviewedSkill,
    SkillFileResult,
    SkillName,
    SkillPick,
    SkillResult,
)
from kinby.core.config import skill_result
from kinby.core.errors import InvalidConfig, McpServerNotFound, SkillNotFound, StaleWrite
from kinby.hub.factories import FactoryStore
from kinby.hub.git_skills import Address, checked_out, found_skills, parse_address
from kinby.hub.mcp_sign_ins import asks_for_sign_in, sign_in_state
from kinby.hub.registry import HubRegistry
from kinby.instance import Instance
from kinby.instance.config_changes import (
    directory_hash,
    file_hash,
    recorded_changes,
    text_diff,
)
from kinby.instance.layout import SKILL_FILE, SKILLS_DIR, SKILLS_LOCK_NAME
from kinby.instance.skills_lock import (
    LockedMcpServer,
    LockedSkill,
    SkillsLock,
    StoredMcpServer,
    lock_hash,
    lock_text,
    read_lock,
    skill_hash,
    write_lock,
)
from kinby.plugins.instance_tools import validate_name, write_skill
from kinby.plugins.skills import load_skill_file

_STORED_MCP_SERVER = TypeAdapter(StoredMcpServer)
_NO_SECRETS: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True)
class PickSync:
    """The picks an update wrote from the library and kept, by name."""

    written: tuple[str, ...]
    kept: tuple[SkillName, ...]

    @property
    def detail(self) -> str:
        done = [
            f"{verb} {', '.join(names)}."
            for verb, names in (("Wrote", self.written), ("Kept the instance's own", self.kept))
            if names
        ]
        return " ".join(done) or "No pick is behind the library."


class Library:
    """Serve the library's entries: the skill folders in *directory*, the MCP server definitions
    in *mcp_servers*, and the hub's factories."""

    def __init__(
        self,
        directory: Path,
        mcp_servers: Path,
        shipped: Path,
        factories: FactoryStore,
        registry: HubRegistry,
    ) -> None:
        self._directory = directory
        self._mcp_servers = mcp_servers
        self._shipped = shipped
        self._factories = factories
        self._registry = registry
        self._adding = threading.Lock()
        # A write or a delete moves folders on the event loop, where every reader of the library
        # runs, so no pick sees a folder half moved. The lock keeps them from landing over an add,
        # whose fetch waits in a thread.
        self._edit_lock = asyncio.Lock()

    def receive(self) -> None:
        """Copy each skill kinby ships that the hub has never copied, and record its hash.

        A shipped skill the user deleted stays deleted, and one the user edited stays edited. An
        unrecorded folder that matches the shipped skill is a copy cut short before its record,
        and is recorded. One that differs is the user's and stays as it is.

        A git skill added before the hub recorded hashes counts as landed as it stands.
        """
        copied = self._registry.shipped_skills()
        self._directory.mkdir(parents=True, exist_ok=True)
        for name, source in _skill_folders(self._shipped).items():
            destination = self._directory / name
            if name in copied:
                continue
            if not destination.exists():
                with TemporaryDirectory(prefix=".copy-", dir=self._directory) as temporary:
                    staged = Path(temporary) / name
                    shutil.copytree(source, staged)
                    staged.rename(destination)
            elif directory_hash(destination) != directory_hash(source):
                continue
            self._registry.record_shipped_skill(name, directory_hash(destination))
        for name in self._registry.unhashed_git_skills():
            if (self._directory / name).is_dir():
                self._registry.record_landed_git_skill(name, directory_hash(self._directory / name))

    def convert(self, instance_paths: Iterable[Path]) -> None:
        """Write each MCP server definition the library and the locks of the instances in
        *instance_paths* hold as the hub writes one, so a definition in the shape before ADR 0127
        is converted. A file that does not parse, and a lock that is a link, are left as they
        are."""
        for file in self._mcp_servers.glob("*.json"):
            with suppress(ValueError):
                content = file.read_text(encoding="utf-8")
                server = _STORED_MCP_SERVER.validate_json(content)
                if _server_text(server) != content:
                    _write_server(file, server)
        for path in instance_paths:
            lock_file = path / SKILLS_LOCK_NAME
            if lock_file.is_symlink():
                continue
            with suppress(ValueError):
                lock = read_lock(path)
                if lock.mcp_servers and lock_text(lock) != lock_file.read_text(encoding="utf-8"):
                    write_lock(path, lock)

    async def list(self, command: LibraryListCommand) -> LibraryListResult:
        factories = await self._factories.list(FactoryListCommand())
        return LibraryListResult(
            entries=[
                *(
                    LibraryEntry(
                        kind=LibraryKind.FACTORY,
                        name=factory.name,
                        description=None,
                        source=LibrarySource.SHIPPED
                        if self._factories.ships(factory.name)
                        else LibrarySource.WRITTEN,
                    )
                    for factory in factories.factories
                ),
                *(
                    LibraryEntry(
                        kind=LibraryKind.MCP_SERVER,
                        name=name,
                        description=None,
                        source=LibrarySource.WRITTEN,
                    )
                    for name in sorted(file.stem for file in self._mcp_servers.glob("*.json"))
                ),
                *(
                    self._entry(name, folder)
                    for name, folder in sorted(_skill_folders(self._directory).items())
                ),
            ]
        )

    async def read_skill(self, command: LibrarySkillReadCommand) -> SkillResult:
        return skill_result(self._folder(command.name))

    async def read_skill_file(self, command: LibrarySkillFileReadCommand) -> SkillFileResult:
        """One of the skill's other files, only by a path its files list."""
        folder = self._folder(command.name)
        if command.path not in skill_result(folder).files:
            raise InvalidConfig(
                {
                    "path": f'The skill "{command.name}" has no other file "{command.path}". '
                    "library.skill.read returns its SKILL.md and lists its other files."
                }
            )
        try:
            content = (folder / command.path).read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidConfig({"path": f"{command.path} is not UTF-8 text."}) from exc
        return SkillFileResult(path=command.path, content=content)

    async def write_skill(self, command: LibrarySkillWriteCommand) -> SkillResult:
        async with self._edit_lock:
            return self._write_skill(command)

    def _write_skill(self, command: LibrarySkillWriteCommand) -> SkillResult:
        if command.hash is not None:
            self._as_read(command.name, command.hash)
        elif command.name in _skill_folders(self._directory):
            raise InvalidConfig({"name": f'The library already holds a skill "{command.name}".'})
        try:
            write_skill(self._directory, command.name, command.content, self._directory)
        except ValueError as exc:
            raise InvalidConfig({"content": str(exc)}) from exc
        return skill_result(self._directory / command.name)

    async def delete_skill(self, command: LibrarySkillDeleteCommand) -> LibraryListResult:
        """Delete the skill from the library, and from no instance (ADR 0091)."""
        async with self._edit_lock:
            self._delete_skill(command)
        return await self.list(LibraryListCommand())

    def _delete_skill(self, command: LibrarySkillDeleteCommand) -> None:
        folder = self._as_read(command.name, command.hash)
        with TemporaryDirectory(prefix=".delete-", dir=self._directory) as temporary:
            folder.rename(Path(temporary) / command.name)
        self._registry.forget_git_skill(command.name)

    async def read_mcp_server(self, command: LibraryMcpServerReadCommand) -> McpServerResult:
        return _mcp_server_result(command.name, self._mcp_server_file(command.name))

    async def write_mcp_server(self, command: LibraryMcpServerWriteCommand) -> McpServerResult:
        file = self._mcp_servers / f"{command.name}.json"
        if command.hash is not None:
            self._mcp_server_as_read(command.name, command.hash)
        elif file.exists():
            raise InvalidConfig(
                {"name": f'The library already holds an MCP server "{command.name}".'}
            )
        self._mcp_servers.mkdir(exist_ok=True)
        _write_server(file, command.server)
        return _mcp_server_result(command.name, file)

    async def delete_mcp_server(self, command: LibraryMcpServerDeleteCommand) -> LibraryListResult:
        """Delete the MCP server from the library."""
        self._mcp_server_as_read(command.name, command.hash).unlink()
        return await self.list(LibraryListCommand())

    async def check(self, command: LibrarySkillCheckCommand) -> LibrarySkillCheckResult:
        return LibrarySkillCheckResult(newer=await asyncio.to_thread(self._check, command.name))

    def _check(self, name: SkillName) -> NewerVersion | None:
        folder = self._folder(name)
        match self._origin(name):
            case GitSource() as git:
                with checked_out(git.url, git.ref or "HEAD") as (commit, tree):
                    if commit == git.commit:
                        return None
                    return _newer(folder, _git_skill(tree, name, git, commit), commit)
            case LibrarySource.SHIPPED if (shipped := self._newer_shipped(name)) is not None:
                return _newer(folder, shipped, None)
        return None

    async def move(self, command: LibrarySkillMoveCommand) -> LibraryListResult:
        """Move the skill to the version a check showed, and no instance with it (ADR 0091)."""
        async with self._edit_lock:
            await asyncio.to_thread(self._move, command)
        return await self.list(LibraryListCommand())

    def _move(self, command: LibrarySkillMoveCommand) -> None:
        name = command.name
        folder = self._as_read(name, command.hash)
        if self._changed_since_landing(name, folder) and not command.overwrite:
            raise InvalidConfig(
                {
                    "overwrite": f'The library\'s skill "{name}" was edited since it landed. '
                    "Overwrite the edits to move it."
                }
            )
        match self._origin(name):
            case GitSource() as git:
                if command.commit is None:
                    raise InvalidConfig(
                        {"commit": f'"{name}" is from git, and moves to the commit a check shows.'}
                    )
                with checked_out(git.url, command.commit) as (commit, tree):
                    _copy_in(_git_skill(tree, name, git, commit), folder, self._directory)
                self._registry.record_git_skill(
                    name, git.model_copy(update={"commit": commit}), directory_hash(folder)
                )
            case LibrarySource.SHIPPED if (shipped := self._newer_shipped(name)) is not None:
                _copy_in(shipped, folder, self._directory)
                self._registry.record_shipped_skill(name, directory_hash(folder))
            case LibrarySource.SHIPPED:
                raise InvalidConfig({"name": f'This kinby ships no newer version of "{name}".'})
            case LibrarySource.WRITTEN:
                raise InvalidConfig(
                    {"name": f'"{name}" was written on the hub, and has no newer version.'}
                )

    async def preview(self, command: LibraryGitPreviewCommand) -> LibraryGitPreviewResult:
        return await asyncio.to_thread(self._preview, parse_address(command.address))

    def _preview(self, address: Address) -> LibraryGitPreviewResult:
        with checked_out(address.url, address.ref or "HEAD") as (commit, tree):
            return LibraryGitPreviewResult(
                url=address.url,
                ref=address.ref,
                commit=commit,
                skills=[
                    PreviewedSkill(
                        name=name,
                        path=str(path),
                        content=(shown := skill_result(tree / path)).content,
                        files=shown.files,
                    )
                    for name, path in sorted(found_skills(tree, address.path).items())
                ],
            )

    async def add(self, command: LibraryGitAddCommand) -> LibraryGitAddResult:
        """Add skills from git at the commit a preview resolved, whatever the ref names now."""
        address = parse_address(command.address)
        async with self._edit_lock:
            return await asyncio.to_thread(self._add, address, command)

    def _add(self, address: Address, command: LibraryGitAddCommand) -> LibraryGitAddResult:
        names = sorted(set(command.skills))
        with checked_out(address.url, command.commit) as (commit, tree), self._adding:
            found = found_skills(tree, address.path)
            # Read under the lock, so a second add of the same name sees the first one's folder.
            folders = _skill_folders(self._directory)
            refusals = [
                f'The library already holds a skill "{name}".'
                if name in folders
                else f'The repository holds no skill "{name}" at {commit}.'
                for name in names
                if name in folders or name not in found
            ]
            if refusals:
                raise InvalidConfig({"skills": " ".join(refusals)})
            for name in names:
                _copy_in(tree / found[name], self._directory / name, self._directory)
                self._registry.record_git_skill(
                    name,
                    GitSource(
                        url=address.url, path=str(found[name]), ref=address.ref, commit=commit
                    ),
                    directory_hash(self._directory / name),
                )
        return LibraryGitAddResult(
            entries=[self._entry(name, self._directory / name) for name in names]
        )

    def refusal(self, skills: Iterable[SkillName], own: Collection[SkillName]) -> str | None:
        """Why an instance whose own skills are *own* cannot pick *skills*, or None if it can."""
        folders = _skill_folders(self._directory)
        refusals = [_refusal(name, folders.get(name), own=name in own) for name in skills]
        return " ".join(filter(None, refusals)) or None

    def picks(self, instance_path: Path) -> InstancePicksResult:
        """The library skills the instance in *instance_path* picked, as its lock records them,
        each with how it stands against the library."""
        _refuse_links(instance_path)
        folders = _skill_folders(self._directory)
        held = instance_path / SKILLS_DIR
        lock = _present(read_lock(instance_path), held)
        return InstancePicksResult(
            picks=[
                SkillPick(
                    name=name,
                    source=entry.source_type,
                    state=_state(entry, held, name, folders.get(name)),
                )
                for name, entry in sorted(lock.skills.items())
            ],
            mcp_servers=[
                McpServerPick(
                    name=name,
                    trust_hints=entry.trust_hints,
                    state=PickState.BEHIND
                    if self.mcp_server(name) not in (None, entry.server)
                    else PickState.UP_TO_DATE,
                    sign_in=sign_in_state(entry),
                    states=entry.instance_states,
                )
                for name, entry in sorted(lock.mcp_servers.items())
            ],
            hash=lock_hash(instance_path),
        )

    async def pick(
        self,
        holder: Instance | Path,
        skills: Sequence[SkillName],
        read: FileHash | None,
        mcp_servers: Sequence[McpServerChoice] = (),
        secrets: Mapping[str, str] = _NO_SECRETS,
    ) -> InstancePicksResult:
        """Make *skills* and *mcp_servers* the picks of *holder*: an instance, whose config changes
        record them, or a workbench's directory, which keeps no config changes.

        Each new pick's folder is copied in from the library, and each dropped one's removed. A
        skill without a lock entry is the agent's own, and is never touched. Every copy and the
        new lock are written aside first, so a failed copy leaves the instance as it was. A new MCP
        server's definition is copied into the lock, and a held one keeps its copy, so a library
        change reaches it only through an update. The hub asks each new MCP server whether it
        needs a sign-in, with its URL and headers filled from the holder's *secrets*, and the lock
        records it.
        """
        path = holder if isinstance(holder, Path) else holder.path
        _refuse_links(path)
        locked = read_lock(path).mcp_servers
        new = {
            choice.name: server
            for choice in mcp_servers
            if choice.name not in locked and (server := self.mcp_server(choice.name)) is not None
        }
        asked = await _sign_ins(new, secrets)
        if lock_hash(path) != read:
            raise StaleWrite(f"{SKILLS_LOCK_NAME} changed since it was read. Read the picks again.")
        held = path / SKILLS_DIR
        lock = _present(read_lock(path), held)
        folders = _skill_folders(self._directory)
        added = sorted(set(skills) - lock.skills.keys())
        dropped = sorted(lock.skills.keys() - set(skills))
        refusal = self.refusal(
            added, {name for name in added if (held / name).exists(follow_symlinks=False)}
        )
        if refusal is not None:
            raise InvalidConfig({"skills": refusal})
        servers = self._picked_servers(lock.mcp_servers, mcp_servers, asked)
        # The lock is a file the agent can edit, so a name in it must stay inside skills/.
        for name in dropped:
            validate_name(name)
        if not added and not dropped and servers == lock.mcp_servers:
            return self.picks(path)
        changed = [ConfigFile(f"{SKILLS_DIR}/{name}") for name in (*added, *dropped)]
        recording = (
            nullcontext()
            if isinstance(holder, Path)
            else recorded_changes(holder, (*changed, ConfigFile(SKILLS_LOCK_NAME)), ConfigActor.APP)
        )
        with TemporaryDirectory(prefix=".pick-", dir=path) as temporary:
            staged, removed = Path(temporary) / "added", Path(temporary) / "dropped"
            removed.mkdir()
            picked = {name: entry for name, entry in lock.skills.items() if name not in dropped}
            for name in added:
                shutil.copytree(folders[name], staged / name)
                picked[name] = LockedSkill.of(staged / name, self._origin(name))
            write_lock(Path(temporary), SkillsLock(skills=picked, mcp_servers=servers))
            with recording:
                held.mkdir(exist_ok=True)
                for name in dropped:
                    if (held / name).exists(follow_symlinks=False):
                        (held / name).rename(removed / name)
                for name in added:
                    (staged / name).rename(held / name)
                (Path(temporary) / SKILLS_LOCK_NAME).replace(path / SKILLS_LOCK_NAME)
        return self.picks(path)

    async def sync(self, instance_path: Path, secrets: Mapping[str, str]) -> PickSync:
        """Bring each pick of the instance in *instance_path* up to the library's (ADR 0091).

        A pick behind the library is written from it, unless the instance edited its copy, which
        is kept. A pick the library no longer holds is left alone. A copy that already matches the
        library, as an interrupted update leaves one, only takes its lock entry. Each picked MCP
        server the library holds is asked again whether it needs a sign-in, with its URL and
        headers filled from *secrets*. The lock is read again once they answer, so a pick changed
        meanwhile stays.
        """
        asked = await _sign_ins(
            {
                name: server
                for name in read_lock(instance_path).mcp_servers
                if (server := self.mcp_server(name)) is not None
            },
            secrets,
        )
        lock = read_lock(instance_path)
        folders = _skill_folders(self._directory)
        held = instance_path / SKILLS_DIR
        written: list[str] = []
        kept: list[SkillName] = []
        relocked = False
        for name, entry in sorted(lock.skills.items()):
            library = folders.get(name)
            latest = None if library is None else skill_hash(library)
            if library is None or latest == entry.computed_hash:
                continue
            copy = _copy_hash(held, name)
            if copy != latest:
                if copy != entry.computed_hash:
                    kept.append(name)
                    continue
                _copy_in(library, held / name, instance_path)
                written.append(name)
            lock.skills[name] = LockedSkill.of(held / name, self._origin(name))
            relocked = True
        for name, entry in sorted(lock.mcp_servers.items()):
            server = self.mcp_server(name) or entry.server
            needs_sign_in = asked.get(name, entry.needs_sign_in)
            if server != entry.server:
                written.append(name)
            if (server, needs_sign_in) != (entry.server, entry.needs_sign_in):
                lock.mcp_servers[name] = entry.model_copy(
                    update={"server": server, "needs_sign_in": needs_sign_in}
                )
                relocked = True
        if relocked:
            write_lock(instance_path, lock)
        return PickSync(written=tuple(written), kept=tuple(kept))

    def _folder(self, name: SkillName) -> Path:
        folder = _skill_folders(self._directory).get(name)
        if folder is None:
            raise SkillNotFound(f'The library has no skill "{name}".')
        return folder

    def _as_read(self, name: SkillName, read: FileHash) -> Path:
        """The folder of the skill *name*, unless it changed since the client read it as *read*."""
        folder = self._folder(name)
        if directory_hash(folder) != read:
            raise StaleWrite(
                f'The library\'s skill "{name}" changed since it was read. Read it again.'
            )
        return folder

    def _picked_servers(
        self,
        held: dict[McpServerName, LockedMcpServer],
        choices: Sequence[McpServerChoice],
        asked: Mapping[McpServerName, bool],
    ) -> dict[McpServerName, LockedMcpServer]:
        """The lock's MCP servers once *choices* are made, each with the tool states its choice
        carries: a held server keeps its copy, and a new one needs a sign-in as *asked* says."""
        servers: dict[McpServerName, LockedMcpServer] = {}
        missing: list[str] = []
        for choice in choices:
            if choice.name in held:
                servers[choice.name] = (
                    held[choice.name]
                    .model_copy(update={"trust_hints": choice.trust_hints})
                    .with_states(choice.states)
                )
            elif (server := self.mcp_server(choice.name)) is not None:
                servers[choice.name] = LockedMcpServer(
                    server=server,
                    trust_hints=choice.trust_hints,
                    needs_sign_in=asked.get(choice.name, False),
                ).with_states(choice.states)
            else:
                missing.append(f'The library has no MCP server "{choice.name}".')
        if missing:
            raise InvalidConfig({"mcp_servers": " ".join(missing)})
        return servers

    def mcp_server(self, name: McpServerName) -> McpServer | None:
        """The library's definition of the MCP server *name*, or None when it holds none."""
        file = self._mcp_servers / f"{name}.json"
        return _STORED_MCP_SERVER.validate_json(file.read_bytes()) if file.is_file() else None

    def _mcp_server_file(self, name: McpServerName) -> Path:
        file = self._mcp_servers / f"{name}.json"
        if not file.is_file():
            raise McpServerNotFound(f'The library has no MCP server "{name}".')
        return file

    def _mcp_server_as_read(self, name: McpServerName, read: FileHash) -> Path:
        """The definition file of the MCP server *name*, unless it changed since the client read it
        as *read*."""
        file = self._mcp_server_file(name)
        if file_hash(file.read_bytes()) != read:
            raise StaleWrite(
                f'The library\'s MCP server "{name}" changed since it was read. Read it again.'
            )
        return file

    def _entry(self, name: SkillName, folder: Path) -> LibraryEntry:
        origin = self._origin(name)
        return LibraryEntry(
            kind=LibraryKind.SKILL,
            name=name,
            description=load_skill_file(folder / SKILL_FILE).description,
            source=LibrarySource.GIT if isinstance(origin, GitSource) else origin,
            git=origin if isinstance(origin, GitSource) else None,
            edited=self._changed_since_landing(name, folder),
            newer=origin is LibrarySource.SHIPPED and self._newer_shipped(name) is not None,
        )

    def _changed_since_landing(self, name: SkillName, folder: Path) -> bool:
        """Whether the user changed the shipped or git skill *name* in *folder* since it landed."""
        landed = self._registry.landed_skills().get(name)
        return landed is not None and directory_hash(folder) != landed

    def _newer_shipped(self, name: SkillName) -> Path | None:
        """The folder of the version of *name* this kinby ships, if it is not the one the library
        took last."""
        shipped = _skill_folders(self._shipped).get(name)
        taken = self._registry.shipped_skills().get(name)
        if shipped is None or taken is None or directory_hash(shipped) == taken:
            return None
        return shipped

    def _origin(self, name: SkillName) -> LibrarySource | GitSource:
        """Where the library's skill *name* came from: its git source, or shipped or written."""
        git = self._registry.git_skills().get(name)
        if git is not None:
            return git
        if name in self._registry.shipped_skills():
            return LibrarySource.SHIPPED
        return LibrarySource.WRITTEN


async def _sign_ins(
    servers: Mapping[McpServerName, McpServer], secrets: Mapping[str, str]
) -> dict[McpServerName, bool]:
    """Whether each of *servers* needs a sign-in, asked all at once."""
    answers = await asyncio.gather(
        *(asks_for_sign_in(server.entry, secrets) for server in servers.values())
    )
    return dict(zip(servers, answers, strict=True))


def _mcp_server_result(name: McpServerName, file: Path) -> McpServerResult:
    content = file.read_bytes()
    return McpServerResult(
        name=name, server=_STORED_MCP_SERVER.validate_json(content), hash=file_hash(content)
    )


def _server_text(server: McpServer) -> str:
    return f"{server.model_dump_json(indent=2)}\n"


def _write_server(file: Path, server: McpServer) -> None:
    staging = file.with_name(f".{file.name}.staging")
    staging.write_text(_server_text(server), encoding="utf-8")
    staging.replace(file)


def _refuse_links(instance_path: Path) -> None:
    """Refuse an instance whose skills folder or lock is a link the hub would follow out of it."""
    for file in (SKILLS_DIR, SKILLS_LOCK_NAME):
        if (instance_path / file).is_symlink():
            raise InvalidConfig(
                {"skills": f"The instance's {file} is a link, so the hub leaves its picks alone."}
            )


def _present(lock: SkillsLock, held: Path) -> SkillsLock:
    """The lock's picks whose folder the instance still holds. A deleted one is no pick."""
    return SkillsLock(
        skills={
            name: entry
            for name, entry in lock.skills.items()
            if (held / name).exists(follow_symlinks=False)
        },
        mcp_servers=lock.mcp_servers,
    )


def _refusal(name: SkillName, folder: Path | None, *, own: bool) -> str | None:
    """Why the library's skill *name*, in *folder*, cannot become a pick, if it cannot.

    *own* says the instance holds a skill of that name already.
    """
    if folder is None:
        return f'The library has no skill "{name}".'
    if own:
        return f'The instance has its own skill "{name}". Rename or delete it to pick this one.'
    if folder.is_symlink() or any(path.is_symlink() for path in folder.rglob("*")):
        return f'The library\'s skill "{name}" holds a link, so it cannot be picked.'
    return None


def _state(entry: LockedSkill, held: Path, name: SkillName, library: Path | None) -> PickState:
    """How the pick *name*, held in *held* and locked as *entry*, stands against *library*, its
    library entry's folder."""
    copy = _copy_hash(held, name)
    latest = None if library is None else skill_hash(library)
    if copy is not None and copy == latest:
        return PickState.UP_TO_DATE
    if copy != entry.computed_hash:
        return PickState.EDITED
    if latest is not None and latest != entry.computed_hash:
        return PickState.BEHIND
    return PickState.UP_TO_DATE


def _copy_hash(held: Path, name: SkillName) -> FileHash | None:
    """The hash of the instance's copy of the pick *name* in its skills folder *held*, or None
    where the hub must not read or write it: the agent can write the lock and the folder, so a
    name could lead out of *held*, and a link could lead out of the instance."""
    try:
        validate_name(name)
    except ValueError:
        return None
    copy = held / name
    if held.is_symlink() or copy.is_symlink() or _linked(copy):
        return None
    return skill_hash(copy)


def _linked(folder: Path) -> bool:
    """Whether *folder* holds a link, whose target the hub must never read."""
    return any(path.is_symlink() for path in folder.rglob("*"))


def _git_skill(tree: Path, name: SkillName, git: GitSource, commit: GitCommit) -> Path:
    """The folder of the skill *name* in *tree*, the files of *git*'s repository at *commit*."""
    found = found_skills(tree, PurePosixPath(git.path))
    if name not in found:
        raise InvalidConfig(
            {"name": f'{git.url} holds no skill "{name}" at {git.path} in {commit}.'}
        )
    return tree / found[name]


def _newer(folder: Path, version: Path, commit: GitCommit | None) -> NewerVersion:
    """The *version* folder, at *commit* for a git skill, as a newer version of *folder*."""
    return NewerVersion(
        commit=commit, hash=directory_hash(folder), diff=text_diff(_texts(folder), _texts(version))
    )


def _texts(folder: Path) -> dict[str, str]:
    """Each file in *folder*, by its path in it."""
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8", errors="replace")
        for path in folder.rglob("*")
        if path.is_file()
    }


def _copy_in(folder: Path, target: Path, staging: Path) -> None:
    """Copy *folder* to *target*, replacing what is there. The copy is staged in *staging*, so no
    reader sees half of one."""
    with TemporaryDirectory(prefix=".pick-", dir=staging) as temporary:
        staged = Path(temporary) / target.name
        shutil.copytree(folder, staged)
        if target.exists():
            shutil.rmtree(target)
        staged.rename(target)


def _skill_folders(directory: Path) -> dict[SkillName, Path]:
    """Each skill folder in *directory*. A hidden one is a copy being staged."""
    if not directory.is_dir():
        return {}
    return {
        SkillName(path.name): path
        for path in directory.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    }
