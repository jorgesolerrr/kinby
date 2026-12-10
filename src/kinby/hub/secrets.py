"""Write secrets to protected files, and keep the hub's own (ADR 0095)."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from kinby.contracts import HubSecretName
from kinby.core.errors import HubSecretNotFound
from kinby.instance.layout import ENV_NAME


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
    """The hub secrets, by name, in one protected file beside the instance registry."""

    def __init__(self, path: Path) -> None:
        self._path = path
        # A replacement the process died in the middle of leaves its values in a second copy.
        staging_path(path).unlink(missing_ok=True)

    def values(self) -> dict[HubSecretName, str]:
        if not self._path.exists():
            return {}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def save(self, name: HubSecretName, value: str) -> None:
        """Create or replace one hub secret."""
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
    instance registry, outside the directory its container mounts at /instance (ADR 0139)."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A replacement the process died in the middle of leaves its values in a second copy.
        for staging in directory.glob("*.replacing"):
            staging.unlink()

    def path(self, instance_id: UUID) -> Path:
        return self._directory / f"{instance_id}{ENV_NAME}"

    def values(self, instance_id: UUID) -> dict[str, str]:
        return _read_dotenv(self.path(instance_id))

    def write(self, instance_id: UUID, secrets: Mapping[str, str]) -> None:
        """Replace every secret the instance holds with *secrets*."""
        replace_protected(self.path(instance_id), _dotenv(secrets))

    def merge(self, instance_id: UUID, secrets: Mapping[str, str]) -> None:
        """Replace the named secrets and keep the rest."""
        self.write(instance_id, self.values(instance_id) | dict(secrets))

    def copy(self, instance_id: UUID, directory: Path) -> None:
        """Merge in the `.env` the instance's *directory* holds, if it holds one."""
        if (legacy := directory / ENV_NAME).exists():
            self.merge(instance_id, _read_dotenv(legacy))

    def take(self, instance_id: UUID, directory: Path) -> None:
        """Move the `.env` the instance's *directory* holds in, and leave no copy there."""
        self.copy(instance_id, directory)
        legacy = directory / ENV_NAME
        legacy.unlink(missing_ok=True)
        staging_path(legacy).unlink(missing_ok=True)

    def delete(self, instance_id: UUID) -> None:
        self.path(instance_id).unlink(missing_ok=True)


def _read_dotenv(path: Path) -> dict[str, str]:
    return {
        name: value
        for name, value in dotenv_values(path, interpolate=False).items()
        if value is not None
    }


def _dotenv(secrets: Mapping[str, str]) -> str:
    return "".join(f"{name}={_dotenv_value(value)}\n" for name, value in secrets.items())


def _dotenv_value(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
