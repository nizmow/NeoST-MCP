"""A small session layer over disk image preparation and the NeoST server client.

``NeoSTHost`` owns lifecycle, media wiring, and tracked relative mouse
coordinates. Application launch timing, fixtures, input scripts, and assertions
belong to callers.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import os
from pathlib import Path
import tempfile

from .image import DiskImage
from .screen import read_ppm_dimensions
from .server import NeoSTError, NeoSTServer, Observation, normalize_mouse_button


def _move_frames(dx: int, dy: int, *, step: int = 8, frames: int = 1) -> int:
    """Return the exact number of guest frames ``NeoSTServer.move`` will advance."""
    if (dx == 0 and dy == 0) or frames == 0:
        return 0
    steps = (max(abs(dx), abs(dy)) + step - 1) // step
    return steps * frames


def _validate_max_frames(max_frames: int | None) -> None:
    if max_frames is not None and (
        isinstance(max_frames, bool) or not isinstance(max_frames, int) or max_frames < 0
    ):
        raise ValueError("max_frames must be a non-negative integer")

# Flags that mount raw/writable disk images or load arbitrary neost.cfg files
# that could mount uncloned master images outside the session artifact dir.
_DISALLOWED_DISK_FLAGS = frozenset({
    "--acsi",
    "--hd",
    "--sd1",
    "--sd2",
    "--from-cfg",
})
_FLOPPY_FLAGS = frozenset({"--disk", "--diskb", "--disk-at"})
_USB_FLAGS = frozenset({"--usb1", "--usb2"})


def _bounded_floppy_clone_name(
    drive: str,
    counter: int,
    source_name: str,
    *,
    max_bytes: int = 255,
) -> str:
    """Build a unique floppy clone basename within POSIX's 255-byte filename limit."""
    prefix = f"drive{drive}-{counter:04d}-"
    parsed = Path(source_name)
    suffix = parsed.suffix
    stem = parsed.stem
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) > 32:
        suffix = ""
        suffix_bytes = b""
    prefix_bytes = prefix.encode("utf-8")
    budget = max_bytes - len(prefix_bytes) - len(suffix_bytes)
    stem_bytes = stem.encode("utf-8")
    if len(stem_bytes) <= budget:
        return f"{prefix}{stem}{suffix}"
    trimmed = stem_bytes[:max(1, budget)].decode("utf-8", errors="ignore")
    if not trimmed:
        trimmed = "disk"
    return f"{prefix}{trimmed}{suffix}"


def _extract_raw_floppy_paths(options: Sequence[str]) -> tuple[Path | None, Path | None]:
    """Return resolved ``(floppy_a, floppy_b)`` paths from validated raw ``--disk``/``--diskb`` flags."""
    floppy_a: Path | None = None
    floppy_b: Path | None = None
    index = 0
    while index < len(options):
        token = options[index]
        flag, has_eq, eq_value = token.partition("=")
        if flag == "--no-disk":
            floppy_a = None
        elif flag in ("--disk", "--diskb"):
            value = eq_value if has_eq else (
                options[index + 1] if index + 1 < len(options) else ""
            )
            if value:
                resolved = Path(value).expanduser().resolve()
                if flag == "--disk":
                    floppy_a = resolved
                else:
                    floppy_b = resolved
            if not has_eq:
                index += 1
        index += 1
    return floppy_a, floppy_b


def _validate_options(options: Sequence[str]) -> list[str]:
    """Reject raw CLI flags that would bypass session-owned disk cloning."""
    validated = [str(opt) for opt in options]
    has_disk_ro = "--disk-ro" in validated
    index = 0
    while index < len(validated):
        token = validated[index]
        flag, has_eq, eq_value = token.partition("=")
        if flag in _DISALLOWED_DISK_FLAGS:
            raise ValueError(
                f"raw option {flag!r} is disallowed in NeoSTHost; "
                "use prepare_image() or pass a session-owned cloned DiskImage"
            )
        if flag in _FLOPPY_FLAGS and not has_disk_ro:
            raise ValueError(
                f"raw floppy option {flag!r} requires '--disk-ro' to avoid "
                "mutating source floppy images in place"
            )
        if flag in _USB_FLAGS:
            spec = eq_value if has_eq else (
                validated[index + 1] if index + 1 < len(validated) else ""
            )
            if spec.startswith("disk:"):
                raise ValueError(
                    f"writable USB disk option {flag!r} ({spec!r}) is disallowed "
                    "in NeoSTHost; use disk-ro: or clone into the session directory"
                )
            if not has_eq:
                index += 1
        index += 1
    return validated


class NeoSTHost:
    """A booted NeoST session with optional disposable disk image and GEMDOS tree."""

    def __init__(self, headless: Path | str, rom: Path | str, output: Path | str, *,
                 options: Sequence[str] = (), image: DiskImage | None = None,
                 floppy_a: DiskImage | None = None, floppy_b: DiskImage | None = None,
                 guest_root: Path | str | None = None, enable_gemdos: bool = True,
                 auto: str | None = None, timeout: float = 180.0,
                 slots: int = 64):
        self.headless = Path(headless)
        self.rom = Path(rom)
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.base_options = _validate_options(options)
        if image is not None:
            self._validate_session_image(image)
        self.image = image
        self.floppies: dict[str, DiskImage] = {}
        if floppy_a is not None:
            self._validate_session_image(floppy_a)
            self.floppies["A"] = floppy_a
        if floppy_b is not None:
            self._validate_session_image(floppy_b)
            self.floppies["B"] = floppy_b
        if guest_root is not None:
            self.guest_root: Path | None = Path(guest_root)
            self.guest_root.mkdir(parents=True, exist_ok=True)
        elif enable_gemdos:
            self.guest_root = self.output / "GEMDRIVE"
            self.guest_root.mkdir(parents=True, exist_ok=True)
        else:
            self.guest_root = None
        self.auto = auto
        self.timeout = timeout
        self.slots = slots
        self._server: NeoSTServer | None = None
        self._mouse: tuple[int, int] | None = None
        self._screen: tuple[int, int] | None = None
        self._calibrated_live_screen: tuple[int, int] | None = None
        self._calibration_count: int = 0
        self._floppy_counter: int = 0

    def _validate_session_image(self, image: DiskImage) -> Path:
        """Ensure ``image`` is a session-owned clone inside ``self.output``."""
        if not isinstance(image, DiskImage):
            raise TypeError("image must be a DiskImage instance")
        if not image.is_clone:
            raise ValueError(
                "NeoSTHost requires a cloned DiskImage (created via "
                "DiskImage.clone() or prepare_image()), never a master image"
            )
        output_root = self.output.resolve()
        image_path = image.path.resolve()
        if not image_path.is_relative_to(output_root) or image_path == output_root:
            raise ValueError(
                f"disk image must reside inside session output directory "
                f"{output_root}: {image.path}"
            )
        if image_path.exists() and image_path.stat().st_nlink > 1:
            raise ValueError(
                f"disk image must not be hardlinked to another path: {image.path}"
            )
        return image_path

    @property
    def server(self) -> NeoSTServer:
        if self._server is None:
            raise RuntimeError("NeoSTHost has not been started")
        return self._server

    @property
    def running(self) -> bool:
        """Whether the underlying NeoSTServer process is started and alive."""
        return self._server is not None and self._server.alive

    @property
    def mouse_position(self) -> tuple[int, int] | None:
        """Current tracked mouse coordinates, or None if uncalibrated."""
        return self._mouse

    @property
    def screen_size(self) -> tuple[int, int] | None:
        """Calibrated screen dimensions ``(width, height)``, or None if uncalibrated."""
        return self._screen

    @property
    def calibration_count(self) -> int:
        """Number of mouse calibration sweeps completed on this host."""
        return self._calibration_count

    def note_screen_size(self, width: int, height: int) -> bool:
        """Invalidate cached mouse tracking if the live framebuffer resolution changed.

        Returns ``True`` if a previously calibrated position was invalidated.
        """
        if (isinstance(width, bool) or isinstance(height, bool) or
                not isinstance(width, int) or not isinstance(height, int) or
                width <= 0 or height <= 0):
            raise ValueError("screen dimensions must be positive integers")
        expected = (
            self._calibrated_live_screen
            if self._calibrated_live_screen is not None
            else self._screen
        )
        if expected is not None and (width, height) != expected:
            self._mouse = None
            self._screen = None
            self._calibrated_live_screen = None
            return True
        return False

    def prepare_image(self, source: Path | str, *,
                      partition_offset: int | None = None,
                      destination_name: str = "disk.img",
                      require_paths: Sequence[str] = ()) -> DiskImage:
        """Clone an ACSI disk image into this host's output directory.

        Call this before :meth:`start`; a running server has already fixed its
        media options for the session.
        """
        if self._server is not None:
            raise RuntimeError("prepare the image before starting NeoSTHost")
        output_root = self.output.resolve()
        destination = (self.output / destination_name).resolve()
        if not destination.is_relative_to(output_root) or destination == output_root:
            raise ValueError(
                f"destination_name must stay inside session output directory: {destination_name}"
            )
        image = DiskImage.clone(source, destination,
                                partition_offset=partition_offset)
        if require_paths:
            image.require_paths(require_paths)
        self.image = image
        return image

    def prepare_floppy(self, drive: str, source: Path | str, *,
                       destination_name: str | None = None) -> DiskImage:
        """Clone a floppy image into this host's output directory for boot-time mount.

        Call this before :meth:`start`; a running server has already fixed its
        boot-time media options (use ``server.insert()`` after start).
        """
        if self._server is not None:
            raise RuntimeError("prepare floppies before starting NeoSTHost")
        normalized_drive = drive.strip().upper() if isinstance(drive, str) else ""
        if normalized_drive not in ("A", "B"):
            raise ValueError("drive must be 'A' or 'B'")
        source_path = Path(source).expanduser().resolve()
        if any(ch in str(source_path) for ch in "\r\n\0"):
            raise ValueError(f"invalid floppy path: {source!r}")
        if not source_path.is_file():
            raise FileNotFoundError(f"floppy image not found: {source_path}")
        if destination_name is None:
            self._floppy_counter += 1
            clone_name = _bounded_floppy_clone_name(
                normalized_drive, self._floppy_counter, source_path.name
            )
            rel_dest = f"floppies/{clone_name}"
        else:
            rel_dest = destination_name
        output_root = self.output.resolve()
        destination = (self.output / rel_dest).resolve()
        if not destination.is_relative_to(output_root) or destination == output_root:
            raise ValueError(
                f"destination_name must stay inside session output directory: {rel_dest}"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        floppy = DiskImage.clone(
            source_path, destination, partition_offset=0, overwrite=False
        )
        self.floppies[normalized_drive] = floppy
        return floppy

    def start(self, *, auto: str | None = None,
              on_spawn: Callable[[NeoSTServer], None] | None = None) -> NeoSTServer:
        """Start the NeoST server; safe to call once per host."""
        if self._server is not None:
            return self._server
        server_dir = self.output / "server"
        server_dir.mkdir(exist_ok=True)
        options = _validate_options(self.base_options)
        if self.image is not None:
            image_path = self._validate_session_image(self.image)
            options += ["--acsi", str(image_path)]
        for drive, flag in (("A", "--disk"), ("B", "--diskb")):
            floppy = self.floppies.get(drive)
            if floppy is None:
                continue
            floppy_path = self._validate_session_image(floppy)
            if drive == "A" and "--no-disk" in options:
                raise ValueError("cannot mount floppy_a when '--no-disk' is enabled")
            if any(opt == flag or opt.startswith(f"{flag}=") for opt in options):
                raise ValueError(f"cannot combine floppy_{drive.lower()} with explicit {flag!r}")
            options += [flag, str(floppy_path)]
        if self.guest_root is not None:
            options += ["--gemdos", str(self.guest_root)]
        selected_auto = auto if auto is not None else self.auto
        if selected_auto is not None:
            options += ["--auto", selected_auto]
        kwargs: dict[str, object] = {
            "options": options,
            "timeout": self.timeout,
            "slots": self.slots,
        }
        if on_spawn is not None:
            kwargs["on_spawn"] = on_spawn
        self._server = NeoSTServer(self.headless, self.rom, server_dir, **kwargs)
        return self._server

    def boot(self, frames: int) -> Observation:
        """Run the initial boot/startup window."""
        return self.server.run_frames(frames)

    def screenshot(self, destination: str | Path) -> Path:
        path = Path(destination)
        if not path.is_absolute():
            path = self.output / path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.server.screenshot(path)
        if path.is_file():
            try:
                width, height = read_ppm_dimensions(path)
            except RuntimeError:
                pass
            else:
                self.note_screen_size(width, height)
        return path

    def run_frames(self, frames: int, timeout: float | None = None) -> Observation:
        return self.server.run_frames(frames, timeout=timeout)

    def run_until(
        self,
        predicate: Callable[[Observation], object],
        *,
        step: int = 30,
        max_frames: int = 20_000,
        timeout: float | None = None,
        initial: Observation | None = None,
    ) -> Observation:
        kwargs: dict[str, object] = {
            "step": step,
            "max_frames": max_frames,
            "timeout": timeout,
        }
        if initial is not None:
            kwargs["initial"] = initial
        return self.server.run_until(predicate, **kwargs)

    def run_until_stable(
        self,
        *,
        step: int = 15,
        stable_steps: int = 2,
        max_frames: int = 2_000,
        timeout: float | None = None,
        initial: Observation | None = None,
    ) -> Observation:
        kwargs: dict[str, object] = {
            "step": step,
            "stable_steps": stable_steps,
            "max_frames": max_frames,
            "timeout": timeout,
        }
        if initial is not None:
            kwargs["initial"] = initial
        return self.server.run_until_stable(**kwargs)

    def run_until_change(
        self,
        *,
        step: int = 15,
        max_frames: int = 2_000,
        timeout: float | None = None,
        initial: Observation | None = None,
    ) -> Observation:
        kwargs: dict[str, object] = {
            "step": step,
            "max_frames": max_frames,
            "timeout": timeout,
        }
        if initial is not None:
            kwargs["initial"] = initial
        return self.server.run_until_change(**kwargs)

    def press_key(self, scancode: int, frames: int = 1) -> Observation:
        return self.server.press_key(scancode, frames=frames)

    def chord(self, scancodes: Sequence[int], frames: int = 1) -> Observation:
        return self.server.chord(scancodes, frames=frames)

    def probe_screen_size(self) -> tuple[int, int] | None:
        """Probe live framebuffer dimensions via a unique temporary PPM, or None if unavailable."""
        fd, raw_path = tempfile.mkstemp(
            dir=self.output,
            prefix=".calibrate-probe-",
            suffix=".ppm",
        )
        os.close(fd)
        probe = Path(raw_path)
        try:
            self.server.screenshot(probe)
            if probe.is_file() and probe.stat().st_size > 0:
                return read_ppm_dimensions(probe)
        finally:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass
        return None

    def _run_calibration(
        self,
        screen: tuple[int, int],
        live_screen: tuple[int, int] | None,
    ) -> tuple[int, int]:
        width, height = screen
        self._mouse = None
        self._screen = None
        self._calibrated_live_screen = None
        self.server.move(-width, height, step=8, frames=1)
        self._screen = (width, height)
        self._mouse = (0, height - 1)
        self._calibrated_live_screen = live_screen
        self._calibration_count += 1
        return self._mouse

    def _plan_absolute(
        self,
        points: Sequence[tuple[int, int]],
        *,
        auto_calibrate: bool,
        caller: str,
    ) -> tuple[bool, tuple[int, int], tuple[int, int] | None, tuple[int, int], int]:
        """Validate targets, probe live screen dimensions, and plan any calibration sweep.

        Returns ``(needs_calibration, screen, live_screen, current_pos, cal_frames)``
        without advancing any guest frames.
        """
        for x, y in points:
            if (isinstance(x, bool) or isinstance(y, bool) or
                    not isinstance(x, int) or not isinstance(y, int)):
                raise ValueError("target coordinates must be integers")
        live = self.probe_screen_size()
        if live is not None:
            self.note_screen_size(live[0], live[1])
        if self._mouse is None or self._screen is None:
            if not auto_calibrate:
                raise RuntimeError(f"call calibrate_mouse() before {caller}()")
            screen = live if live is not None else (640, 400)
            width, height = screen
            for x, y in points:
                if not (0 <= x < width and 0 <= y < height):
                    raise ValueError(
                        f"target ({x}, {y}) is outside screen bounds "
                        f"0..{width - 1} x 0..{height - 1}"
                    )
            cal_frames = _move_frames(-width, height, step=8, frames=1)
            return True, screen, live, (0, height - 1), cal_frames
        width, height = self._screen
        for x, y in points:
            if not (0 <= x < width and 0 <= y < height):
                raise ValueError(
                    f"target ({x}, {y}) is outside calibrated screen bounds "
                    f"0..{width - 1} x 0..{height - 1}"
                )
        return False, self._screen, live, self._mouse, 0

    def _move_to_calibrated(self, x: int, y: int) -> tuple[int, int]:
        assert self._mouse is not None
        dx = x - self._mouse[0]
        dy = y - self._mouse[1]
        try:
            self.server.move(dx, dy, step=8, frames=1)
        except BaseException:
            self._mouse = None
            raise
        self._mouse = (x, y)
        return self._mouse

    def calibrate_mouse(
        self,
        screen: tuple[int, int] | None = None,
        *,
        max_frames: int | None = None,
    ) -> tuple[int, int]:
        """Move to the bottom-left screen edge and set a known origin.

        When ``screen`` is ``None``, probes the live framebuffer dimensions
        via a unique temporary screenshot (falling back to ``(640, 400)``).
        """
        _validate_max_frames(max_frames)
        if screen is not None:
            width, height = screen
            if (isinstance(width, bool) or isinstance(height, bool) or
                    not isinstance(width, int) or not isinstance(height, int) or
                    width <= 0 or height <= 0):
                raise ValueError("screen dimensions must be positive integers")
            sweep_frames = _move_frames(-width, height, step=8, frames=1)
            if max_frames is not None and sweep_frames > max_frames:
                raise ValueError(
                    f"calibration sweep frames ({sweep_frames}) exceeds limit {max_frames}"
                )
            live = self.probe_screen_size()
            return self._run_calibration((width, height), live)
        live = self.probe_screen_size()
        resolved = live if live is not None else (640, 400)
        width, height = resolved
        sweep_frames = _move_frames(-width, height, step=8, frames=1)
        if max_frames is not None and sweep_frames > max_frames:
            raise ValueError(
                f"calibration sweep frames ({sweep_frames}) exceeds limit {max_frames}"
            )
        return self._run_calibration(resolved, live)

    def move_rel(self, dx: int, dy: int, *, step: int = 8, frames: int = 1) -> None:
        """Move relatively by ``dx``/``dy`` and update tracked coordinates if calibrated."""
        try:
            self.server.move(dx, dy, step=step, frames=frames)
        except BaseException:
            if self._mouse is not None:
                self._mouse = None
            raise
        if self._mouse is not None:
            new_x = self._mouse[0] + dx
            new_y = self._mouse[1] + dy
            if self._screen is not None:
                width, height = self._screen
                new_x = max(0, min(width - 1, new_x))
                new_y = max(0, min(height - 1, new_y))
            self._mouse = (new_x, new_y)

    def move_to(
        self,
        x: int,
        y: int,
        *,
        auto_calibrate: bool = True,
        max_frames: int | None = None,
    ) -> tuple[int, int]:
        """Move to absolute guest screen coordinates from the tracked position.

        Checks live framebuffer dimensions before reusing cached tracking, and
        when uncalibrated (or after a resolution change) calibrates
        automatically if ``auto_calibrate`` is ``True``.
        """
        _validate_max_frames(max_frames)
        needs_cal, screen, live, cur_pos, cal_frames = self._plan_absolute(
            [(x, y)], auto_calibrate=auto_calibrate, caller="move_to"
        )
        move_frames = _move_frames(x - cur_pos[0], y - cur_pos[1], step=8, frames=1)
        total_frames = cal_frames + move_frames
        if max_frames is not None and total_frames > max_frames:
            raise ValueError(
                f"mouse move frames ({total_frames}) exceeds limit {max_frames}"
            )
        if needs_cal:
            self._run_calibration(screen, live)
        return self._move_to_calibrated(x, y)

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        button: int | str = 1,
        *,
        frames: int = 1,
        clicks: int = 1,
        gap_frames: int = 3,
        auto_calibrate: bool = True,
        max_frames: int | None = None,
    ) -> Observation:
        """Click at the current position, or move to ``(x, y)`` first."""
        _validate_max_frames(max_frames)
        btn = normalize_mouse_button(button)
        if (any(not isinstance(v, int) or isinstance(v, bool) for v in (frames, clicks, gap_frames)) or
                not 1 <= frames <= 10_000_000 or clicks < 1 or
                not 0 <= gap_frames <= 10_000_000):
            raise ValueError("invalid click arguments")
        click_frames = clicks * 2 * frames + (clicks - 1) * gap_frames
        if x is not None or y is not None:
            if x is None or y is None:
                raise ValueError("pass both x and y, or neither")
            needs_cal, screen, live, cur_pos, cal_frames = self._plan_absolute(
                [(x, y)], auto_calibrate=auto_calibrate, caller="move_to"
            )
            move_frames = _move_frames(x - cur_pos[0], y - cur_pos[1], step=8, frames=1)
            total_frames = cal_frames + move_frames + click_frames
            if max_frames is not None and total_frames > max_frames:
                raise ValueError(
                    f"click frames ({total_frames}) exceeds limit {max_frames}"
                )
            if needs_cal:
                self._run_calibration(screen, live)
            self._move_to_calibrated(x, y)
        elif max_frames is not None and click_frames > max_frames:
            raise ValueError(
                f"click frames ({click_frames}) exceeds limit {max_frames}"
            )
        return self.server.click(btn, frames=frames, clicks=clicks, gap_frames=gap_frames)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: int | str = 1,
        step: int = 8,
        frames: int = 1,
        hold_frames: int = 1,
        auto_calibrate: bool = True,
        max_frames: int | None = None,
    ) -> Observation:
        """Move to ``(x1, y1)``, hold ``button``, drag to ``(x2, y2)``, and release."""
        _validate_max_frames(max_frames)
        btn = normalize_mouse_button(button)
        if (any(not isinstance(v, int) or isinstance(v, bool) for v in (step, frames, hold_frames)) or
                not 1 <= step <= 127 or not 0 <= frames <= 10_000_000 or
                not 1 <= hold_frames <= 10_000_000):
            raise ValueError("invalid drag arguments")
        needs_cal, screen, live, cur_pos, cal_frames = self._plan_absolute(
            [(x1, y1), (x2, y2)], auto_calibrate=auto_calibrate, caller="drag"
        )
        start_move_frames = _move_frames(x1 - cur_pos[0], y1 - cur_pos[1], step=8, frames=1)
        drag_frames = 2 * hold_frames + _move_frames(x2 - x1, y2 - y1, step=step, frames=frames)
        total_frames = cal_frames + start_move_frames + drag_frames
        if max_frames is not None and total_frames > max_frames:
            raise ValueError(
                f"drag frames ({total_frames}) exceeds limit {max_frames}"
            )
        if needs_cal:
            self._run_calibration(screen, live)
        self._move_to_calibrated(x1, y1)
        try:
            obs = self.server.drag(
                x2 - x1,
                y2 - y1,
                button=btn,
                step=step,
                frames=frames,
                hold_frames=hold_frames,
            )
        except BaseException:
            self._mouse = None
            raise
        self._mouse = (x2, y2)
        return obs

    def save_state(self, slot: int = 0) -> None:
        self.server.save(slot)

    def load_state(self, slot: int = 0) -> Observation:
        obs = self.server.load(slot)
        self._mouse = None
        self._screen = None
        self._calibrated_live_screen = None
        return obs

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()

    def __enter__(self) -> "NeoSTHost":
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        try:
            self.close()
        except NeoSTError:
            if exc_type is None:
                raise
