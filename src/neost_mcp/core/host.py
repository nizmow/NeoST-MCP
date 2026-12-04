"""A small session layer over disk image preparation and the NeoST server client.

``NeoSTHost`` owns lifecycle, media wiring, and tracked relative mouse
coordinates. Application launch timing, fixtures, input scripts, and assertions
belong to callers.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .image import DiskImage
from .server import NeoSTError, NeoSTServer, Observation


class NeoSTHost:
    """A booted NeoST session with optional disposable disk image and GEMDOS tree."""

    def __init__(self, headless: Path | str, rom: Path | str, output: Path | str, *,
                 options: Sequence[str] = (), image: DiskImage | None = None,
                 guest_root: Path | str | None = None, enable_gemdos: bool = True,
                 auto: str | None = None, timeout: float = 180.0,
                 slots: int = 64):
        self.headless = Path(headless)
        self.rom = Path(rom)
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.image = image
        if guest_root is not None:
            self.guest_root: Path | None = Path(guest_root)
            self.guest_root.mkdir(parents=True, exist_ok=True)
        elif enable_gemdos:
            self.guest_root = self.output / "GEMDRIVE"
            self.guest_root.mkdir(parents=True, exist_ok=True)
        else:
            self.guest_root = None
        self.base_options = list(options)
        self.auto = auto
        self.timeout = timeout
        self.slots = slots
        self._server: NeoSTServer | None = None
        self._mouse: tuple[int, int] | None = None
        self._screen: tuple[int, int] | None = None

    @property
    def server(self) -> NeoSTServer:
        if self._server is None:
            raise RuntimeError("NeoSTHost has not been started")
        return self._server

    @property
    def mouse_position(self) -> tuple[int, int] | None:
        """Current tracked mouse coordinates, or None if uncalibrated."""
        return self._mouse

    def prepare_image(self, source: Path | str, *,
                      partition_offset: int = 1024,
                      destination_name: str = "disk.img",
                      require_paths: Sequence[str] = ()) -> DiskImage:
        """Clone an ACSI disk image into this host's output directory.

        Call this before :meth:`start`; a running server has already fixed its
        media options for the session.
        """
        if self._server is not None:
            raise RuntimeError("prepare the image before starting NeoSTHost")
        image = DiskImage.clone(source, self.output / destination_name,
                                partition_offset=partition_offset)
        if require_paths:
            image.require_paths(require_paths)
        self.image = image
        return image

    def start(self, *, auto: str | None = None) -> NeoSTServer:
        """Start the NeoST server; safe to call once per host."""
        if self._server is not None:
            return self._server
        server_dir = self.output / "server"
        server_dir.mkdir(exist_ok=True)
        options = list(self.base_options)
        if self.image is not None:
            options += ["--acsi", str(self.image.path)]
        if self.guest_root is not None:
            options += ["--gemdos", str(self.guest_root)]
        selected_auto = auto if auto is not None else self.auto
        if selected_auto is not None:
            options += ["--auto", selected_auto]
        self._server = NeoSTServer(self.headless, self.rom, server_dir,
                                   options=options, timeout=self.timeout,
                                   slots=self.slots)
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
        return path

    def run_frames(self, frames: int, timeout: float | None = None) -> Observation:
        return self.server.run_frames(frames, timeout=timeout)

    def press_key(self, scancode: int, frames: int = 1) -> Observation:
        return self.server.press_key(scancode, frames=frames)

    def chord(self, scancodes: Sequence[int], frames: int = 1) -> Observation:
        return self.server.chord(scancodes, frames=frames)

    def calibrate_mouse(self, screen: tuple[int, int] = (640, 400)) -> tuple[int, int]:
        """Move to the bottom-left screen edge and set a known origin."""
        width, height = screen
        if width <= 0 or height <= 0:
            raise ValueError("screen dimensions must be positive")
        self.server.move(-width, height, step=8, frames=1)
        self._screen = (width, height)
        self._mouse = (0, height - 1)
        return self._mouse

    def move_rel(self, dx: int, dy: int, *, step: int = 8, frames: int = 1) -> None:
        """Move relatively by ``dx``/``dy`` and update tracked coordinates if calibrated."""
        self.server.move(dx, dy, step=step, frames=frames)
        if self._mouse is not None:
            new_x = self._mouse[0] + dx
            new_y = self._mouse[1] + dy
            if self._screen is not None:
                width, height = self._screen
                new_x = max(0, min(width - 1, new_x))
                new_y = max(0, min(height - 1, new_y))
            self._mouse = (new_x, new_y)

    def move_to(self, x: int, y: int) -> tuple[int, int]:
        """Move to absolute guest screen coordinates from the tracked position."""
        if self._mouse is None:
            raise RuntimeError("call calibrate_mouse() before move_to()")
        dx = x - self._mouse[0]
        dy = y - self._mouse[1]
        self.server.move(dx, dy, step=8, frames=1)
        self._mouse = (x, y)
        return self._mouse

    def click(self, x: int | None = None, y: int | None = None,
              button: int = 1, *, frames: int = 1) -> Observation:
        """Click at the current position, or move to (x, y) first."""
        if x is not None or y is not None:
            if x is None or y is None:
                raise ValueError("pass both x and y, or neither")
            self.move_to(x, y)
        return self.server.click(button, frames=frames)

    def save_state(self, slot: int = 0) -> None:
        self.server.save(slot)

    def load_state(self, slot: int = 0) -> Observation:
        return self.server.load(slot)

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
