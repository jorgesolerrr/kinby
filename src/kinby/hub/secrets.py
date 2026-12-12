"""Write secrets to protected files, and keep the hub's own (ADR 0095)."""

import errno
import json
import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from kinby.contracts import HubSecretName
from kinby.core.errors import HubSecretNotFound
from kinby.core.redaction import SecretRegistry
from kinby.instance.layout import ENV_NAME
from kinby.plugins.hub import HUB_SCOPES_VARIABLE, HUB_URL_VARIABLE

#: What the hub tells an instance in its environment beside its secrets, and is no secret.
_ROUTE_VARIABLES = frozenset({HUB_URL_VARIABLE, HUB_SCOPES_VARIABLE})


def write_protected(path: Path, body: str) -> None:
    """Close the file to everyone else before the first secret byte lands in it."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(body)
    path.chmod(0o600)


def staging_path(path: Path) -> Path:
    """Where a replacement of *path* is written before its rename."""
    return path.with_name(f"{path.name}.replacing")


def replace_protected(path: Path, body: str) -> None:
    """Replace the file through one rename.

    A failure leaves the previous file in place and removes the staging file,
    so the values are not left in a second copy.
    """
    staging = staging_path(path)
    try:
        write_protected(staging, body)
        staging.replace(path)
    except OSError:
        staging.unlink(missing_ok=True)
        raise


class HubSecrets:
    """The hub secrets, by name, in one protected file beside the instance registry. Each value
    is redacted by *redaction* from the moment the hub holds it."""

    def __init__(self, path: Path, redaction: SecretRegistry) -> None:
        self._path = path
        self._redaction = redaction
        # A replacement the process died in the middle of leaves its values in a second copy.
        staging_path(path).unlink(missing_ok=True)
        for value in self.values().values():
            redaction.register(value)

    def values(self) -> dict[HubSecretName, str]:
        if not self._path.exists():
            return {}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def save(self, name: HubSecretName, value: str) -> None:
        """Create or replace one hub secret."""
        self._redaction.register(value)
        self._write(self.values() | {name: value})

    def delete(self, name: HubSecretName) -> None:
        secrets = self.values()
        if secrets.pop(name, None) is None:
            raise HubSecretNotFound(f'Hub secret "{name}" was not found.')
        self._write(secrets)

    def _write(self, secrets: dict[HubSecretName, str]) -> None:
        replace_protected(self._path, json.dumps(secrets))


class InstanceSecrets:
    """Each managed instance's and workbench's secrets, in a protected `.env` of its own beside the
    instance registry, outside the directory its container mounts at /instance (ADR 0139). Each
    value but the hub route's is redacted by *redaction* from the moment the hub holds it."""

    def __init__(self, directory: Path, redaction: SecretRegistry) -> None:
        self._directory = directory
        self._redaction = redaction
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A replacement the process died in the middle of leaves its values in a second copy.
        for staging in directory.glob("*.replacing"):
            staging.unlink()
        for path in directory.glob(f"*{ENV_NAME}"):
            self._register(_read_dotenv(path))

    def path(self, instance_id: UUID) -> Path:
        return self._directory / f"{instance_id}{ENV_NAME}"

    def values(self, instance_id: UUID) -> dict[str, str]:
        return _read_dotenv(self.path(instance_id))

    def write(self, instance_id: UUID, secrets: Mapping[str, str]) -> None:
        """Replace every secret the instance holds with *secrets*."""
        self._register(secrets)
        replace_protected(self.path(instance_id), _dotenv(secrets))

    def merge(self, instance_id: UUID, secrets: Mapping[str, str]) -> None:
        """Replace the named secrets and keep the rest."""
        self.write(instance_id, self.values(instance_id) | dict(secrets))

    def copy(self, instance_id: UUID, directory: Path) -> bool:
        """Hold what the `.env` in the instance's *directory* holds, and nothing held before: an
        instance being adopted has no secrets here yet but those its previous runtime reads.
        Without one, an earlier adoption already moved it here, so what is held stays.

        Returns whether a `.env` was copied from *directory*.
        """
        if (values := _regular_dotenv(directory / ENV_NAME)) is not None:
            self.write(instance_id, values)
            return True
        return False

    def take(self, instance_id: UUID, directory: Path) -> None:
        """Move in the `.env` an older hub left in the instance's *directory*, and leave nothing
        by that name there.

        Once secrets are held here, the directory's `.env` is the container's own writing, so it
        is deleted unread.
        """
        legacy = directory / ENV_NAME
        if not self.path(instance_id).exists():
            self.write(instance_id, _regular_dotenv(legacy) or {})
        for left in (legacy, staging_path(legacy)):
            with suppress(FileNotFoundError, IsADirectoryError):
                left.unlink()

    def delete(self, instance_id: UUID) -> None:
        self.path(instance_id).unlink(missing_ok=True)

    def _register(self, secrets: Mapping[str, str]) -> None:
        for name, value in secrets.items():
            if name not in _ROUTE_VARIABLES:
                self._redaction.register(value)


def _read_dotenv(path: Path) -> dict[str, str]:
    return {
        name: value
        for name, value in dotenv_values(path, interpolate=False).items()
        if value is not None
    }


def _regular_dotenv(path: Path) -> dict[str, str] | None:
    """The values in the regular file at *path*, or None when something else is there.

    The container writes this directory, so a link is never followed, and a pipe is never waited
    on.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            return None
        raise
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        return None
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        return {
            name: value
            for name, value in dotenv_values(stream=handle, interpolate=False).items()
            if value is not None
        }


def _dotenv(secrets: Mapping[str, str]) -> str:
    return "".join(f"{name}={_dotenv_value(value)}\n" for name, value in secrets.items())


def _dotenv_value(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
