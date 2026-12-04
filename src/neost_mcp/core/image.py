"""Clone and manipulate disposable Atari FAT disk images via mtools.

This module owns the host-side disk image operations shared by NeoST sessions
and scenarios. It does not assume a particular guest OS or application layout.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import os
from pathlib import Path
import shutil
import tempfile

from .common import run


def validate_guest_path(guest: str, *, allow_root: bool = True) -> str:
    """Validate that an mtools operand targets the ``-i`` image (``::`` drive).

    Without a ``::`` prefix, mtools resolves another configured drive (e.g.
    ``a:/...`` or ``c:/...``) or a host path instead of the selected image.
    """
    if not isinstance(guest, str) or not guest:
        raise ValueError("guest path must be a non-empty string")
    if any(ch in guest for ch in "\r\n\0"):
        raise ValueError("guest path must not contain CR, LF, or NUL")
    if not guest.startswith("::"):
        raise ValueError(
            f"guest path must target the selected image via '::' prefix: {guest!r}"
        )
    remainder = guest[2:]
    if not allow_root and not remainder.strip("/\\"):
        raise ValueError(f"guest path must specify a path inside the image: {guest!r}")
    return guest


class DiskImage:
    """A writable disk image with an mtools partition selector."""

    def __init__(self, path: Path | str, partition_offset: int = 1024, *,
                 cloned_from: Path | None = None):
        if isinstance(partition_offset, bool) or not isinstance(partition_offset, int) or partition_offset < 0:
            raise ValueError("partition_offset must be a non-negative integer")
        self.path = Path(path)
        self.partition_offset = partition_offset
        self.cloned_from = Path(cloned_from) if cloned_from is not None else None

    @property
    def is_clone(self) -> bool:
        """Whether this DiskImage was created by :meth:`clone`."""
        return self.cloned_from is not None

    @property
    def image_spec(self) -> str:
        """Path in the ``image@@offset`` form accepted by mtools."""
        return f"{self.path}@@{self.partition_offset}"

    @classmethod
    def clone(cls, source: Path | str, destination: Path | str, *,
              partition_offset: int = 1024, timeout: int = 120,
              overwrite: bool = False) -> "DiskImage":
        """Copy an image, preferring a reflink and falling back to a full copy.

        Refuses to clone onto the source image itself (including via symlinks or
        hardlinks) and stages through a temporary file so failure cleanup never
        deletes the source or a pre-existing destination.

        When ``overwrite`` is ``False`` (the default), publication uses an
        atomic link so concurrent callers cannot silently overwrite each other.
        """
        source_path = Path(source)
        dest_path = Path(destination)
        if not source_path.is_file():
            raise RuntimeError(f"source image not found: {source_path}")
        if dest_path.is_dir():
            raise ValueError(f"destination must be a file path, not a directory: {dest_path}")

        source_resolved = source_path.resolve()
        dest_resolved = dest_path.resolve()
        if source_resolved == dest_resolved:
            raise ValueError(f"destination must differ from source image: {source_path}")
        if dest_path.exists() and os.path.samefile(source_path, dest_path):
            raise ValueError(f"destination must differ from source image: {source_path}")
        if not overwrite and (dest_path.exists() or dest_path.is_symlink()):
            raise FileExistsError(
                f"destination already exists; choose a fresh path: {dest_path}"
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=dest_path.parent, prefix=".neost-clone-"
        ) as tmpdir:
            staged = Path(tmpdir) / (dest_path.name or "disk.img")
            result = run(["cp", "--reflink=auto", str(source_path), str(staged)],
                         timeout=timeout)
            if result.returncode:
                staged.unlink(missing_ok=True)
                try:
                    shutil.copy2(source_path, staged)
                except OSError as error:
                    raise RuntimeError(
                        f"could not clone {source_path}: {result.stdout.strip() or error}"
                    ) from error
            if overwrite:
                os.replace(staged, dest_path)
            else:
                try:
                    os.link(staged, dest_path)
                except FileExistsError:
                    raise FileExistsError(
                        f"destination already exists; choose a fresh path: {dest_path}"
                    ) from None
                finally:
                    staged.unlink(missing_ok=True)
        return cls(dest_path, partition_offset, cloned_from=source_resolved)

    def require_paths(self, guest_paths: Iterable[str], *,
                      timeout: int = 30) -> None:
        """Require the selected partition to contain all specified guest paths."""
        for guest in guest_paths:
            guest = validate_guest_path(guest, allow_root=True)
            result = run(["mdir", "-i", self.image_spec, guest], timeout=timeout)
            if result.returncode:
                raise RuntimeError(
                    f"{self.path} does not contain {guest}: {result.stdout}"
                )

    def verify_magic(self, guest: str = "::/MAGX.INF",
                     timeout: int = 30) -> None:
        """Convenience wrapper requiring a MagiC ``MAGX.INF`` file."""
        self.require_paths((guest,), timeout=timeout)

    def list_dir(self, guest: str = "::/", *, timeout: int = 30) -> str:
        """List files at ``guest`` via ``mdir``."""
        guest = validate_guest_path(guest, allow_root=True)
        result = run(["mdir", "-i", self.image_spec, guest], timeout=timeout)
        if result.returncode:
            raise RuntimeError(f"could not list {guest} in {self.path}: {result.stdout}")
        return result.stdout

    def mkdir(self, guest: str, timeout: int = 30) -> None:
        """Create a guest directory; an already-existing directory is fine."""
        guest = validate_guest_path(guest, allow_root=False)
        result = run(["mmd", "-i", self.image_spec, guest], timeout=timeout)
        if result.returncode and "exists" not in result.stdout.lower():
            raise RuntimeError(f"could not create {guest}: {result.stdout}")

    def exists(self, guest: str, timeout: int = 30) -> bool:
        """Test a literal guest path without treating media errors as absence."""
        guest = validate_guest_path(guest, allow_root=True)
        result = run(["env", "LC_ALL=C", "mdir", "-i", self.image_spec, guest],
                     timeout=timeout)
        if result.returncode == 0:
            return True
        if result.returncode == 1 and result.stdout.strip() == f'mdir: File "{guest}" not found':
            return False
        raise RuntimeError(f"could not inspect {guest}: {result.stdout}")

    def remove(self, guest: str, *, tree: bool = False) -> None:
        """Ensure a guest path is absent before installing or running a case."""
        guest = validate_guest_path(guest, allow_root=False)
        if not self.exists(guest):
            return
        result = run(["mdeltree" if tree else "mdel", "-i", self.image_spec, guest],
                     timeout=60)
        if result.returncode or self.exists(guest):
            raise RuntimeError(f"could not remove {guest}: {result.stdout}")

    def copy_in(self, local: Path | str, guest: str, timeout: int = 60) -> None:
        """Copy one host file into the image."""
        guest = validate_guest_path(guest, allow_root=True)
        local_path = Path(local).resolve()
        if not local_path.is_file():
            raise RuntimeError(f"missing local file: {local_path}")
        result = run(["mcopy", "-o", "-i", self.image_spec, str(local_path), guest],
                     timeout=timeout)
        if result.returncode:
            raise RuntimeError(
                f"could not install {local_path.name} as {guest}: {result.stdout}"
            )

    def copy_out(self, guest: str, local: Path | str, timeout: int = 60) -> None:
        """Copy one guest file out of the image to an explicit file path."""
        guest = validate_guest_path(guest, allow_root=False)
        local_path = Path(local).expanduser().resolve()
        if local_path.is_dir():
            raise ValueError(
                f"local destination must be a file path, not a directory: {local_path}"
            )
        image_resolved = self.path.resolve()
        if local_path == image_resolved or (
            local_path.exists() and image_resolved.exists() and os.path.samefile(local_path, image_resolved)
        ):
            raise ValueError(
                f"refusing to extract guest file onto the disk image itself: {local_path}"
            )
        local_path.parent.mkdir(parents=True, exist_ok=True)
        result = run(["mcopy", "-o", "-i", self.image_spec, guest, str(local_path)],
                     timeout=timeout)
        if result.returncode:
            raise RuntimeError(
                f"could not extract {guest} to {local_path}: {result.stdout}"
            )

    def install(self, files: Iterable[tuple[Path | str, str]] |
                Mapping[Path | str, str]) -> None:
        """Copy an ordered bundle of host files to guest paths."""
        entries = files.items() if isinstance(files, Mapping) else files
        for local, guest in entries:
            self.copy_in(local, guest)


# Backwards-compatible alias for callers migrating from AKM's neost_image.py.
MagiCImage = DiskImage
