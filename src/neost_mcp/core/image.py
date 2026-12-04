"""Clone, create, and manipulate disposable Atari FAT disk images.

This module owns host-side disk image operations shared by NeoST sessions and
scenarios:
- Automatic AHDI / DOS MBR / superfloppy partition offset detection.
- Pure-stdlib Atari AHDI + FAT16 ACSI hard disk image creation.
- Atomic reflink cloning and ``mtools`` FAT manipulation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
import os
from pathlib import Path
import shutil
import struct
import tempfile

from .common import run

_SECTOR_SIZE = 512
_AHDI_PARTITION_IDS = (b"GEM", b"BGM", b"RAW", b"F32")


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


def detect_partition_offset(path: Path | str, *, partition_index: int = 0) -> int:
    """Inspect sector 0 of ``path`` and return the byte offset of partition ``partition_index``.

    Detection order:
    1. Atari AHDI root sector (``0x1C6``, ``p_flg & 0x01``, ``p_id`` in
       ``GEM``/``BGM``/``RAW``/``F32``, big-endian ``p_st * 512``).
    2. DOS MBR partition table (``0x1BE``, signature ``0x55AA``, little-endian
       LBA start ``* 512``).
    3. Unpartitioned superfloppy / raw FAT filesystem (``0``).
    """
    if isinstance(partition_index, bool) or not isinstance(partition_index, int) or partition_index < 0:
        raise ValueError("partition_index must be a non-negative integer")
    image_path = Path(path)
    if not image_path.is_file():
        raise FileNotFoundError(f"disk image not found: {image_path}")
    file_size = image_path.stat().st_size
    if file_size < _SECTOR_SIZE:
        return 0
    with image_path.open("rb") as stream:
        sector0 = stream.read(_SECTOR_SIZE)
    if len(sector0) < _SECTOR_SIZE:
        return 0
    total_sectors = file_size // _SECTOR_SIZE

    # 1. Atari AHDI root sector (4 x 12-byte partition descriptors at 0x1C6)
    ahdi_starts: list[int] = []
    for slot in range(4):
        base = 0x1C6 + slot * 12
        p_flg = sector0[base]
        p_id = sector0[base + 1:base + 4]
        p_st, p_siz = struct.unpack(">II", sector0[base + 4:base + 12])
        if (
            (p_flg & 0x01)
            and p_id in _AHDI_PARTITION_IDS
            and p_st > 0
            and p_siz > 0
            and p_st + p_siz <= total_sectors
        ):
            ahdi_starts.append(p_st)
    if ahdi_starts:
        if partition_index >= len(ahdi_starts):
            raise IndexError(
                f"AHDI partition index {partition_index} out of range "
                f"(found {len(ahdi_starts)} active partition(s))"
            )
        return ahdi_starts[partition_index] * _SECTOR_SIZE

    # 2. DOS MBR (signature 0x55AA at 0x1FE, 4 x 16-byte entries at 0x1BE)
    if sector0[510:512] == b"\x55\xAA":
        mbr_starts: list[int] = []
        valid_table = True
        for slot in range(4):
            base = 0x1BE + slot * 16
            status = sector0[base]
            part_type = sector0[base + 4]
            lba_start, lba_count = struct.unpack("<II", sector0[base + 8:base + 16])
            if status not in (0x00, 0x80):
                valid_table = False
                break
            if part_type != 0:
                if lba_start == 0 or lba_count == 0 or lba_start + lba_count > total_sectors:
                    valid_table = False
                    break
                mbr_starts.append(lba_start)
        if valid_table and mbr_starts:
            if partition_index >= len(mbr_starts):
                raise IndexError(
                    f"MBR partition index {partition_index} out of range "
                    f"(found {len(mbr_starts)} partition(s))"
                )
            return mbr_starts[partition_index] * _SECTOR_SIZE

    # 3. Superfloppy / unpartitioned FAT volume
    return 0


def _atari_checksum_16(sector: bytes | bytearray) -> int:
    total = 0
    for offset in range(0, _SECTOR_SIZE, 2):
        total = (total + ((sector[offset] << 8) | sector[offset + 1])) & 0xFFFF
    return total


def _format_fat_label(label: str) -> bytes:
    if not isinstance(label, str):
        raise ValueError("label must be a string")
    cleaned = label.strip().upper()
    if len(cleaned) > 11:
        raise ValueError(f"FAT volume label must be at most 11 characters: {label!r}")
    if any(not (0x20 <= ord(ch) <= 0x7E) or ch in '."/\\[]:;|=,*?' for ch in cleaned):
        raise ValueError(f"FAT volume label contains invalid characters: {label!r}")
    return cleaned.encode("ascii").ljust(11, b" ")


def _encode_83_name(name: str) -> bytes:
    """Encode an 8.3 DOS/TOS filename into an 11-byte FAT directory entry name."""
    if not name or "/" in name or "\\" in name:
        raise ValueError(f"expected a bare 8.3 filename, got {name!r}")
    upper = name.upper()
    if upper in (".", ".."):
        raise ValueError(f"invalid FAT filename: {name!r}")
    if "." in upper:
        stem, ext = upper.split(".", 1)
        if "." in ext:
            raise ValueError(f"FAT 8.3 filename cannot contain multiple dots: {name!r}")
    else:
        stem, ext = upper, ""
    if not (1 <= len(stem) <= 8) or len(ext) > 3:
        raise ValueError(f"filename does not fit TOS 8.3 limits: {name!r}")
    invalid = set(' "/\\[]:;|=,+*?<>')
    for part in (stem, ext):
        if any(not (0x21 <= ord(ch) <= 0x7E) or ch in invalid for ch in part):
            raise ValueError(f"invalid characters in TOS 8.3 filename: {name!r}")
    return stem.encode("ascii").ljust(8, b" ") + ext.encode("ascii").ljust(3, b" ")


def _choose_fat16_geometry(part_sectors: int) -> tuple[int, int, int]:
    """Choose ``(sectors_per_cluster, sectors_per_fat, data_clusters)`` for FAT16."""
    reserved = 1
    num_fats = 2
    root_entries = 512
    root_dir_sectors = (root_entries * 32) // _SECTOR_SIZE

    # Prefer 2 sectors/cluster (classic Atari GEMDOS default) when it yields a
    # valid FAT16 cluster count (4085..65524), falling back to 1 or larger powers of 2.
    for spc in (2, 1, 4, 8, 16, 32, 64):
        spf = 1
        for _ in range(8):
            data_sectors = part_sectors - reserved - num_fats * spf - root_dir_sectors
            if data_sectors <= 0:
                spf = -1
                break
            clusters = data_sectors // spc
            needed = math.ceil((clusters + 2) / (_SECTOR_SIZE // 2))
            if needed == spf:
                break
            spf = needed
        if spf <= 0:
            continue
        data_sectors = part_sectors - reserved - num_fats * spf - root_dir_sectors
        clusters = data_sectors // spc
        if 4085 <= clusters <= 65524:
            return spc, spf, clusters
    raise ValueError(
        f"cannot form a valid FAT16 filesystem for {part_sectors} sectors "
        "(use size_mb between 3 and 512)"
    )


def _normalize_copy_files(
    copy_files: Iterable[Path | str | tuple[Path | str, str]] | Mapping[Path | str, str] | None,
) -> list[tuple[Path, str]]:
    if copy_files is None:
        return []
    entries: list[tuple[Path, str]] = []
    if isinstance(copy_files, Mapping):
        for local, guest in copy_files.items():
            entries.append((Path(local), str(guest)))
    else:
        for item in copy_files:
            if isinstance(item, tuple):
                local, guest = item
                entries.append((Path(local), str(guest)))
            else:
                local_path = Path(item)
                entries.append((local_path, local_path.name))
    return entries


def _write_ahdi_fat16_image(
    destination: Path,
    *,
    size_mb: int,
    label: str,
    root_files: list[tuple[Path, bytes]],
) -> None:
    """Write a complete non-bootable Atari AHDI + FAT16 image in pure Python."""
    total_sectors = (size_mb * 1024 * 1024) // _SECTOR_SIZE
    part_start = 1
    part_sectors = total_sectors - part_start
    spc, spf, data_clusters = _choose_fat16_geometry(part_sectors)
    reserved = 1
    num_fats = 2
    root_entries = 512
    root_dir_sectors = (root_entries * 32) // _SECTOR_SIZE
    label_bytes = _format_fat_label(label)

    # 1. Sector 0: Atari AHDI root sector (non-bootable: checksum != 0x1234)
    ahdi = bytearray(_SECTOR_SIZE)
    struct.pack_into(">I", ahdi, 0x1C2, total_sectors)
    part_id = b"GEM" if part_sectors <= 32768 else b"BGM"
    ahdi[0x1C6] = 0x01  # active, non-bootable
    ahdi[0x1C7:0x1CA] = part_id
    struct.pack_into(">II", ahdi, 0x1CA, part_start, part_sectors)
    if _atari_checksum_16(ahdi) == 0x1234:
        struct.pack_into(">H", ahdi, 0x1FE, 0x0001)

    # 2. Partition boot sector (BPB)
    bpb = bytearray(_SECTOR_SIZE)
    bpb[0:3] = b"\xEB\x3C\x90"
    bpb[3:11] = b"NEOST   "
    struct.pack_into("<H", bpb, 0x0B, _SECTOR_SIZE)
    bpb[0x0D] = spc
    struct.pack_into("<H", bpb, 0x0E, reserved)
    bpb[0x10] = num_fats
    struct.pack_into("<H", bpb, 0x11, root_entries)
    struct.pack_into("<H", bpb, 0x13, part_sectors if part_sectors < 65536 else 0)
    bpb[0x15] = 0xF8
    struct.pack_into("<H", bpb, 0x16, spf)
    struct.pack_into("<H", bpb, 0x18, 32)  # sectors per track
    struct.pack_into("<H", bpb, 0x1A, 64)  # heads
    struct.pack_into("<I", bpb, 0x1C, part_start)
    struct.pack_into("<I", bpb, 0x20, 0 if part_sectors < 65536 else part_sectors)
    bpb[0x24] = 0x80
    bpb[0x26] = 0x29
    struct.pack_into("<I", bpb, 0x27, 0x4E454F53)
    bpb[0x2B:0x36] = label_bytes
    bpb[0x36:0x3E] = b"FAT16   "
    bpb[510:512] = b"\x55\xAA"
    if _atari_checksum_16(bpb) == 0x1234:
        bpb[0x40] = 0x01

    # 3. FAT table & root directory
    fat = bytearray(spf * _SECTOR_SIZE)
    fat[0:4] = b"\xF8\xFF\xFF\xFF"

    root_dir = bytearray(root_dir_sectors * _SECTOR_SIZE)
    dir_slot = 0
    if label.strip():
        root_dir[0:11] = label_bytes
        root_dir[11] = 0x08  # ATTR_VOLUME_ID
        struct.pack_into("<H", root_dir, 24, 0x0021)  # 1980-01-01
        dir_slot = 1

    cluster_bytes = spc * _SECTOR_SIZE
    next_cluster = 2
    file_extents: list[tuple[int, bytes]] = []
    seen_names: set[bytes] = set()

    for local_path, name_83 in root_files:
        if name_83 in seen_names:
            raise ValueError(f"duplicate root filename in copy_files: {name_83.decode('ascii').strip()!r}")
        seen_names.add(name_83)
        if dir_slot >= root_entries:
            raise ValueError(f"root directory full (max {root_entries} entries)")
        payload = local_path.read_bytes()
        file_size = len(payload)
        if file_size == 0:
            first_cluster = 0
        else:
            needed_clusters = math.ceil(file_size / cluster_bytes)
            if next_cluster - 2 + needed_clusters > data_clusters:
                raise ValueError(
                    f"image ({size_mb} MiB) out of space while adding {local_path}"
                )
            first_cluster = next_cluster
            for idx in range(needed_clusters):
                cur = first_cluster + idx
                nxt = 0xFFFF if idx + 1 == needed_clusters else cur + 1
                struct.pack_into("<H", fat, cur * 2, nxt)
            next_cluster += needed_clusters
            file_extents.append((first_cluster, payload))

        off = dir_slot * 32
        root_dir[off:off + 11] = name_83
        root_dir[off + 11] = 0x20  # ATTR_ARCHIVE
        struct.pack_into("<H", root_dir, off + 24, 0x0021)  # 1980-01-01
        struct.pack_into("<H", root_dir, off + 26, first_cluster)
        struct.pack_into("<I", root_dir, off + 28, file_size)
        dir_slot += 1

    # 4. Write sparse-friendly image with exact byte length
    part_offset = part_start * _SECTOR_SIZE
    fat1_offset = part_offset + reserved * _SECTOR_SIZE
    fat2_offset = fat1_offset + spf * _SECTOR_SIZE
    root_offset = fat2_offset + spf * _SECTOR_SIZE
    data_offset = root_offset + root_dir_sectors * _SECTOR_SIZE

    with destination.open("wb") as stream:
        stream.truncate(total_sectors * _SECTOR_SIZE)
        stream.seek(0)
        stream.write(ahdi)
        stream.seek(part_offset)
        stream.write(bpb)
        stream.seek(fat1_offset)
        stream.write(fat)
        stream.seek(fat2_offset)
        stream.write(fat)
        stream.seek(root_offset)
        stream.write(root_dir)
        for start_cluster, payload in file_extents:
            stream.seek(data_offset + (start_cluster - 2) * cluster_bytes)
            stream.write(payload)


class DiskImage:
    """A writable disk image with an mtools partition selector."""

    def __init__(self, path: Path | str, partition_offset: int | None = None, *,
                 cloned_from: Path | None = None):
        if partition_offset is not None:
            if (isinstance(partition_offset, bool) or
                    not isinstance(partition_offset, int) or
                    partition_offset < 0):
                raise ValueError("partition_offset must be a non-negative integer")
        self.path = Path(path)
        self._partition_offset: int | None = (
            partition_offset
            if partition_offset is not None
            else (detect_partition_offset(self.path) if self.path.is_file() else None)
        )
        self.cloned_from = Path(cloned_from) if cloned_from is not None else None

    @property
    def partition_offset(self) -> int:
        """Byte offset of the selected FAT partition (auto-detected when omitted)."""
        if self._partition_offset is None:
            if self.path.is_file():
                self._partition_offset = detect_partition_offset(self.path)
            else:
                return 0
        return self._partition_offset

    @property
    def is_clone(self) -> bool:
        """Whether this DiskImage is a disposable image created by ``clone`` or ``create_ahdi_fat16``."""
        return self.cloned_from is not None

    @property
    def image_spec(self) -> str:
        """Path in the ``image@@offset`` form accepted by mtools."""
        return f"{self.path}@@{self.partition_offset}"

    @classmethod
    def create_ahdi_fat16(
        cls,
        path: Path | str,
        *,
        size_mb: int = 8,
        label: str = "NEOSTHD",
        copy_files: Iterable[Path | str | tuple[Path | str, str]] | Mapping[Path | str, str] | None = None,
        overwrite: bool = False,
    ) -> "DiskImage":
        """Create a disposable non-bootable Atari AHDI + FAT16 ACSI disk image.

        Writes an Atari AHDI root sector (checksum != ``0x1234``, partition 0 at
        sector 1 / offset 512) and formats partition 0 as FAT16 in pure Python
        (no ``mformat`` required).

        ``copy_files`` accepts an iterable of host paths (copied into the root
        directory using their basename), ``(local_path, guest_path)`` tuples, or
        a ``{local_path: guest_path}`` mapping. Root-level 8.3 files are written
        directly in pure Python; subdirectory targets (e.g. ``::/AUTO/APP.PRG``)
        fall back to ``mtools``.
        """
        if isinstance(size_mb, bool) or not isinstance(size_mb, int) or not 3 <= size_mb <= 512:
            raise ValueError("size_mb must be an integer between 3 and 512 for FAT16")
        dest_path = Path(path)
        if dest_path.is_dir():
            raise ValueError(f"destination must be a file path, not a directory: {dest_path}")
        if not overwrite and (dest_path.exists() or dest_path.is_symlink()):
            raise FileExistsError(
                f"destination already exists; choose a fresh path: {dest_path}"
            )

        _format_fat_label(label)
        normalized_files = _normalize_copy_files(copy_files)
        root_files: list[tuple[Path, bytes]] = []
        subdir_files: list[tuple[Path, str]] = []

        for local_path, guest in normalized_files:
            resolved_local = local_path.expanduser().resolve()
            if not resolved_local.is_file():
                raise RuntimeError(f"missing local file: {resolved_local}")
            stripped = guest[2:] if guest.startswith("::") else guest
            if ":" in stripped:
                raise ValueError(f"guest path must not specify an alternate drive: {guest!r}")
            stripped = stripped.lstrip("/\\")
            if not stripped:
                raise ValueError(f"guest path must specify a filename: {guest!r}")
            parts = [p for p in stripped.replace("\\", "/").split("/") if p]
            if any(p in (".", "..") for p in parts):
                raise ValueError(f"guest path must not contain '.' or '..': {guest!r}")
            if len(parts) > 1:
                subdir_files.append((resolved_local, "::/" + "/".join(parts)))
            else:
                root_files.append((resolved_local, _encode_83_name(parts[0])))

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=dest_path.parent, prefix=".neost-create-"
        ) as tmpdir:
            staged = Path(tmpdir) / (dest_path.name or "disk.img")
            _write_ahdi_fat16_image(
                staged,
                size_mb=size_mb,
                label=label,
                root_files=root_files,
            )
            if subdir_files:
                staged_img = cls(staged, partition_offset=_SECTOR_SIZE, cloned_from=staged)
                created_dirs: set[str] = set()
                for local_file, guest_target in subdir_files:
                    parts = guest_target[3:].split("/")[:-1]
                    cur = "::"
                    for part in parts:
                        cur = f"{cur}/{part}"
                        if cur not in created_dirs:
                            staged_img.mkdir(cur)
                            created_dirs.add(cur)
                    staged_img.copy_in(local_file, guest_target)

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

        resolved_dest = dest_path.resolve()
        return cls(dest_path, partition_offset=_SECTOR_SIZE, cloned_from=resolved_dest)

    @classmethod
    def clone(cls, source: Path | str, destination: Path | str, *,
              partition_offset: int | None = None, timeout: int = 120,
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
