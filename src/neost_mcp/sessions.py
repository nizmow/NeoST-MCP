"""Multi-session lifecycle manager, concurrency locking, and disk write guard."""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import secrets
import shutil
import signal
import threading
import time
from typing import TypeVar
import weakref

from .config import Config, VALID_MACHINES, VALID_MEMORY_SIZES, load_config
from .core.common import (
    acquire_headless,
    create_output,
    discover_roms,
    mtools_available,
    resolve_rom,
    run,
)
from .core.host import (
    NeoSTHost,
    _bounded_floppy_clone_name,
    _extract_raw_floppy_paths,
    _validate_options,
)
from .core.image import DiskImage
from .core.server import (
    NeoSTError,
    NeoSTServer,
    NeoSTTransportError,
    Observation,
    WaitTimeoutError,
)
from .keymap import (
    detect_rom_keyboard_layout,
    normalize_layout,
    parse_key,
    send_events,
    type_text,
)

T = TypeVar("T")

_MAX_HISTORY = 64


class SessionError(RuntimeError):
    """Base error for session manager failures."""


class SessionNotFoundError(SessionError):
    """Requested session ID does not exist."""


class SessionClosedError(SessionError):
    """Requested session has already been closed or died."""


class SessionLimitError(SessionError):
    """Maximum concurrent session limit reached."""


class DiskGuardError(SessionError):
    """Refused an unsafe disk write operation outside tracked clones."""


@dataclass
class SessionRecord:
    """State and lock for one managed NeoST session."""

    session_id: str
    host: NeoSTHost
    rom: Path
    artifact_dir: Path
    profile: str | None = None
    machine: str | None = None
    keyboard_layout: str = "us"
    cloned_disk: Path | None = None
    floppy_a: Path | None = None
    floppy_b: Path | None = None
    identity: str = ""
    created_at: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    last_observation: Observation | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    closed: bool = False
    dead_reason: str | None = None
    screenshot_counter: int = 0
    floppy_counter: int = 0

    def summary(self, *, now: float | None = None) -> dict[str, object]:
        current = time.monotonic() if now is None else now
        obs = self.last_observation
        return {
            "session_id": self.session_id,
            "alive": not self.closed and self.host.running,
            "identity": self.identity,
            "profile": self.profile,
            "machine": self.machine,
            "keyboard_layout": self.keyboard_layout,
            "rom": str(self.rom),
            "artifact_dir": str(self.artifact_dir),
            "cloned_disk": str(self.cloned_disk) if self.cloned_disk is not None else None,
            "floppy_a": str(self.floppy_a) if self.floppy_a is not None else None,
            "floppy_b": str(self.floppy_b) if self.floppy_b is not None else None,
            "frame": obs.frame if obs is not None else None,
            "screen": obs.screen if obs is not None else None,
            "uptime_seconds": round(max(0.0, current - self.created_at), 3),
            "idle_seconds": round(max(0.0, current - self.last_activity), 3),
            "dead_reason": self.dead_reason,
        }


@dataclass(frozen=True)
class _ClosedSessionMeta:
    session_id: str
    artifact_dir: Path
    dead_reason: str | None


def _atexit_cleanup(manager_ref: "weakref.ReferenceType[SessionManager]") -> None:
    manager = manager_ref()
    if manager is not None:
        manager.shutdown()


class SessionManager:
    """Thread-safe manager for headless NeoST sessions and cloned disk images.

    Guarantees:
    - Per-session ``RLock`` serializes every protocol exchange.
    - Concurrency cap (``config.max_sessions``) is enforced atomically across
      concurrent startups.
    - Transport/timeout failures terminate and reap ``neost-headless`` and mark
      the session dead while preserving its log files.
    - Mutating disk operations only touch images cloned and tracked inside
      ``config.artifact_root`` that are not currently mounted by a live session.
    - Idle sessions are automatically reaped after ``config.idle_timeout``.
    - ``atexit`` and optional ``SIGTERM``/``SIGINT`` handlers close all active
      emulator processes cleanly.
    """

    def __init__(
        self,
        config: Config | None = None,
        *,
        start_reaper: bool = True,
        reaper_interval: float = 15.0,
        register_atexit: bool = True,
        register_signals: bool = False,
    ):
        self.config = config if config is not None else load_config()
        if reaper_interval <= 0:
            raise ValueError("reaper_interval must be positive")
        self._reaper_interval = float(reaper_interval)
        self._registry_lock = threading.RLock()
        self._sessions: dict[str, SessionRecord] = {}
        self._history: OrderedDict[str, _ClosedSessionMeta] = OrderedDict()
        self._cloned_images: dict[Path, DiskImage] = {}
        self._starting = 0
        self._starting_hosts: set[NeoSTHost] = set()
        self._starting_servers: set[NeoSTServer] = set()
        self._starting_disks: set[Path] = set()
        self._shutting_down = False
        self._shutdown_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self._previous_signal_handlers: dict[int, object] = {}

        if register_atexit:
            atexit.register(_atexit_cleanup, weakref.ref(self))
        if register_signals:
            self.install_signal_handlers()
        if start_reaper and self.config.idle_timeout > 0:
            self._reaper_thread = threading.Thread(
                target=self._reaper_loop,
                name="neost-mcp-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    def _terminate_for_signal(self) -> None:
        """Emergency non-blocking process kill safe to invoke from a signal handler."""
        self._shutting_down = True
        self._shutdown_event.set()
        acquired = self._registry_lock.acquire(blocking=False)
        try:
            records = list(self._sessions.values())
            starting_hosts = list(self._starting_hosts)
            starting_servers = list(self._starting_servers)
        except RuntimeError:
            records = []
            starting_hosts = []
            starting_servers = []
        finally:
            if acquired:
                self._registry_lock.release()
        for record in records:
            record.closed = True
            record.dead_reason = "signal termination"
            server = record.host._server
            if server is not None:
                try:
                    server._terminate()
                except Exception:
                    pass
        for host in starting_hosts:
            server = host._server
            if server is not None:
                try:
                    server._terminate()
                except Exception:
                    pass
        for server in starting_servers:
            try:
                server._terminate()
            except Exception:
                pass

    def install_signal_handlers(self) -> None:
        """Install SIGTERM/SIGINT handlers that terminate all sessions before chaining."""
        if threading.current_thread() is not threading.main_thread():
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            if sig in self._previous_signal_handlers:
                continue
            previous = signal.getsignal(sig)
            self._previous_signal_handlers[sig] = previous

            def _handler(signum: int, frame: object, prev: object = previous) -> None:
                self._terminate_for_signal()
                if callable(prev):
                    prev(signum, frame)
                elif prev == signal.SIG_DFL:
                    signal.signal(signum, signal.SIG_DFL)
                    os.kill(os.getpid(), signum)

            signal.signal(sig, _handler)

    def _reaper_loop(self) -> None:
        while not self._shutdown_event.wait(self._reaper_interval):
            try:
                self.reap_dead()
                self.reap_idle()
            except Exception:
                # Never let an unexpected error terminate the background reaper.
                pass

    def _record_history(self, record: SessionRecord) -> None:
        """Must be called with ``self._registry_lock`` held."""
        self._history[record.session_id] = _ClosedSessionMeta(
            session_id=record.session_id,
            artifact_dir=record.artifact_dir,
            dead_reason=record.dead_reason,
        )
        self._history.move_to_end(record.session_id)
        while len(self._history) > _MAX_HISTORY:
            self._history.popitem(last=False)

    def _artifact_root_resolved(self) -> Path:
        root = self.config.artifact_root.expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def info(self) -> dict[str, object]:
        """Report discovered binaries, ROMs, profiles, mtools, and limits."""
        self.reap_dead()
        headless_path: str | None = None
        headless_version: str | None = None
        appimage_path: str | None = None
        app_root: Path | None = None
        headless_error: str | None = None
        neost_mode = "unavailable"

        has_direct_candidate = (
            self.config.headless is not None
            or bool(os.environ.get("NEOST_HEADLESS"))
            or shutil.which("neost-headless") is not None
        )
        if has_direct_candidate:
            try:
                binary, app_root = acquire_headless(
                    explicit=self.config.headless,
                    appimage=None,
                    scratch=None,
                )
                headless_path = str(binary)
                neost_mode = "binary"
                ver = run([str(binary), "--version"], timeout=10)
                if ver.returncode == 0:
                    headless_version = ver.stdout.strip()
            except Exception as error:
                headless_error = str(error)
        else:
            env_appimage = os.environ.get("NEOST_APPIMAGE")
            candidate = (
                self.config.appimage
                if self.config.appimage is not None
                else (Path(env_appimage) if env_appimage else None)
            )
            if candidate is not None:
                resolved = candidate.expanduser().resolve()
                if resolved.is_file():
                    appimage_path = str(resolved)
                    neost_mode = "appimage"
                else:
                    headless_error = f"NeoST AppImage not found: {resolved}"
            else:
                headless_error = (
                    "NeoST headless executable not found on PATH; set NEOST_HEADLESS, "
                    "NEOST_APPIMAGE, or pass an explicit path"
                )

        roms = discover_roms(app_root=app_root, rom_dir=self.config.rom_dir)
        with self._registry_lock:
            active_count = len(self._sessions)
            cloned_count = len(self._cloned_images)

        return {
            "neost_mode": neost_mode,
            "neost_headless": headless_path,
            "neost_appimage": appimage_path,
            "neost_version": headless_version,
            "neost_error": headless_error,
            "roms": {name: str(path) for name, path in roms.items()},
            "profiles": {
                name: profile.to_dict()
                for name, profile in sorted(self.config.profiles.items())
            },
            "mtools": mtools_available(),
            "artifact_root": str(self.config.artifact_root),
            "config_path": str(self.config.config_path) if self.config.config_path else None,
            "max_sessions": self.config.max_sessions,
            "active_sessions": active_count,
            "tracked_cloned_disks": cloned_count,
            "idle_timeout": self.config.idle_timeout,
            "default_timeout": self.config.default_timeout,
            "max_run_frames": self.config.max_run_frames,
        }

    def start_session(
        self,
        *,
        profile: str | None = None,
        machine: str | None = None,
        mem: str | None = None,
        mono: bool | None = None,
        rom: str | Path | None = None,
        no_disk: bool | None = None,
        gemdos_dir: str | Path | None = None,
        enable_gemdos: bool | None = None,
        acsi_source: str | Path | None = None,
        partition_offset: int | None = None,
        require_paths: Sequence[str] = (),
        floppy_a: str | Path | None = None,
        floppy_b: str | Path | None = None,
        auto: str | None = None,
        extra_options: Sequence[str] = (),
        slots: int | None = None,
        timeout: float | None = None,
        keyboard_layout: str | None = None,
    ) -> dict[str, object]:
        """Start a new isolated headless NeoST session."""
        # Validate inputs before reserving a slot or creating directories.
        selected_profile = None
        if profile is not None:
            if profile not in self.config.profiles:
                raise ValueError(
                    f"unknown profile {profile!r}; available: {sorted(self.config.profiles)}"
                )
            selected_profile = self.config.profiles[profile]

        eff_machine = machine if machine is not None else (
            selected_profile.machine if selected_profile else None
        )
        if eff_machine is not None and eff_machine not in VALID_MACHINES:
            raise ValueError(
                f"invalid machine {eff_machine!r}; expected one of {sorted(VALID_MACHINES)}"
            )

        eff_mem = mem if mem is not None else (
            selected_profile.mem if selected_profile else None
        )
        if eff_mem is not None and eff_mem not in VALID_MEMORY_SIZES:
            raise ValueError(
                f"invalid mem {eff_mem!r}; expected one of {sorted(VALID_MEMORY_SIZES)}"
            )

        eff_mono = mono if mono is not None else (
            selected_profile.mono if selected_profile else False
        )
        if floppy_a is not None and no_disk is True:
            raise ValueError("cannot pass both floppy_a and no_disk=True")
        if floppy_a is not None:
            eff_no_disk = False
        else:
            eff_no_disk = no_disk if no_disk is not None else (
                selected_profile.no_disk if selected_profile else True
            )

        floppy_a_source: Path | None = None
        if floppy_a is not None:
            if any(ch in str(floppy_a) for ch in "\r\n\0"):
                raise ValueError(f"invalid floppy_a path: {floppy_a!r}")
            floppy_a_source = Path(floppy_a).expanduser().resolve()
            if not floppy_a_source.is_file():
                raise FileNotFoundError(f"floppy_a image not found: {floppy_a_source}")
        floppy_b_source: Path | None = None
        if floppy_b is not None:
            if any(ch in str(floppy_b) for ch in "\r\n\0"):
                raise ValueError(f"invalid floppy_b path: {floppy_b!r}")
            floppy_b_source = Path(floppy_b).expanduser().resolve()
            if not floppy_b_source.is_file():
                raise FileNotFoundError(f"floppy_b image not found: {floppy_b_source}")
        eff_enable_gemdos = enable_gemdos if enable_gemdos is not None else (
            selected_profile.enable_gemdos if selected_profile else True
        )
        eff_auto = auto if auto is not None else (
            selected_profile.auto if selected_profile else None
        )
        eff_slots = slots if slots is not None else (
            selected_profile.slots if selected_profile else 64
        )
        eff_timeout = (
            timeout if timeout is not None else (
                selected_profile.timeout
                if selected_profile is not None and selected_profile.timeout is not None
                else self.config.default_timeout
            )
        )
        eff_rom = rom if rom is not None else (
            selected_profile.rom if selected_profile else None
        )
        eff_keyboard_layout: str | None = (
            normalize_layout(keyboard_layout)
            if keyboard_layout is not None
            else (
                normalize_layout(selected_profile.keyboard_layout)
                if selected_profile is not None and selected_profile.keyboard_layout is not None
                else None
            )
        )

        options: list[str] = []
        if eff_machine is not None:
            options.extend(["--machine", eff_machine])
        if eff_mem is not None:
            options.extend(["--mem", eff_mem])
        if eff_mono:
            options.append("--mono")
        if eff_no_disk:
            options.append("--no-disk")
        if selected_profile is not None:
            options.extend(selected_profile.extra_options)
        options.extend(extra_options)
        # Validate raw options upfront before touching the filesystem.
        _validate_options(options)
        if floppy_a_source is not None:
            if "--no-disk" in options:
                raise ValueError("cannot pass both floppy_a and '--no-disk'")
            if any(opt == "--disk" or opt.startswith("--disk=") for opt in options):
                raise ValueError("cannot combine floppy_a with explicit '--disk'")
        if floppy_b_source is not None:
            if any(opt == "--diskb" or opt.startswith("--diskb=") for opt in options):
                raise ValueError("cannot combine floppy_b with explicit '--diskb'")

        # Reap crashed sessions before enforcing concurrency cap.
        self.reap_dead()

        with self._registry_lock:
            if self._shutting_down:
                raise SessionClosedError("SessionManager is shutting down")
            if len(self._sessions) + self._starting >= self.config.max_sessions:
                raise SessionLimitError(
                    f"maximum concurrent sessions ({self.config.max_sessions}) reached"
                )
            self._starting += 1

        host: NeoSTHost | None = None
        spawned_server: NeoSTServer | None = None
        starting_disk: Path | None = None

        def _on_spawn(srv: NeoSTServer) -> None:
            nonlocal spawned_server
            spawned_server = srv
            with self._registry_lock:
                self._starting_servers.add(srv)
                if self._shutting_down:
                    srv._terminate()

        try:
            session_id = secrets.token_hex(6)
            artifact_root = self._artifact_root_resolved()
            artifact_dir = create_output(
                None, parent=artifact_root, prefix=f"session-{session_id}"
            )
            scratch_dir = artifact_dir / "scratch"
            headless, app_root = acquire_headless(
                explicit=self.config.headless,
                appimage=self.config.appimage,
                scratch=scratch_dir,
            )
            resolved_rom = resolve_rom(
                explicit=eff_rom,
                app_root=app_root,
                rom_dir=self.config.rom_dir,
            )
            detected_layout = (
                eff_keyboard_layout
                if eff_keyboard_layout is not None
                else detect_rom_keyboard_layout(resolved_rom)
            )

            host = NeoSTHost(
                headless=headless,
                rom=resolved_rom,
                output=artifact_dir,
                options=options,
                guest_root=Path(gemdos_dir).expanduser().resolve() if gemdos_dir is not None else None,
                enable_gemdos=eff_enable_gemdos,
                auto=eff_auto,
                timeout=eff_timeout,
                slots=eff_slots,
            )

            cloned_image: DiskImage | None = None
            if acsi_source is not None:
                cloned_image = host.prepare_image(
                    acsi_source,
                    partition_offset=partition_offset,
                    require_paths=require_paths,
                )
                starting_disk = cloned_image.path.resolve()

            floppy_counter = 0
            raw_floppy_a, raw_floppy_b = _extract_raw_floppy_paths(options)
            mounted_floppy_a: Path | None = raw_floppy_a
            mounted_floppy_b: Path | None = raw_floppy_b
            if floppy_a_source is not None:
                floppy_counter += 1
                clone_name_a = _bounded_floppy_clone_name(
                    "A", floppy_counter, floppy_a_source.name
                )
                cloned_a = host.prepare_floppy(
                    "A",
                    floppy_a_source,
                    destination_name=f"floppies/{clone_name_a}",
                )
                mounted_floppy_a = cloned_a.path
            if floppy_b_source is not None:
                floppy_counter += 1
                clone_name_b = _bounded_floppy_clone_name(
                    "B", floppy_counter, floppy_b_source.name
                )
                cloned_b = host.prepare_floppy(
                    "B",
                    floppy_b_source,
                    destination_name=f"floppies/{clone_name_b}",
                )
                mounted_floppy_b = cloned_b.path

            with self._registry_lock:
                if self._shutting_down:
                    raise SessionClosedError("SessionManager is shutting down")
                self._starting_hosts.add(host)
                if starting_disk is not None:
                    self._starting_disks.add(starting_disk)

            server = host.start(on_spawn=_on_spawn)
            initial_obs = server.observe()
            now = time.monotonic()
            record = SessionRecord(
                session_id=session_id,
                host=host,
                rom=resolved_rom,
                artifact_dir=artifact_dir,
                profile=profile,
                machine=eff_machine,
                keyboard_layout=detected_layout,
                cloned_disk=starting_disk,
                floppy_a=mounted_floppy_a,
                floppy_b=mounted_floppy_b,
                identity=server.identity,
                created_at=now,
                last_activity=now,
                last_observation=initial_obs,
                floppy_counter=floppy_counter,
            )

            with self._registry_lock:
                if self._shutting_down:
                    raise SessionClosedError("SessionManager shut down during startup")
                self._sessions[session_id] = record
                if cloned_image is not None and starting_disk is not None:
                    self._cloned_images[starting_disk] = cloned_image
                self._starting_hosts.discard(host)
                if spawned_server is not None:
                    self._starting_servers.discard(spawned_server)
                if starting_disk is not None:
                    self._starting_disks.discard(starting_disk)

            host = None  # Ownership transferred to self._sessions.
            return record.summary(now=now)
        except BaseException:
            if host is not None:
                try:
                    host.close()
                except Exception:
                    pass
            elif spawned_server is not None:
                try:
                    spawned_server._terminate()
                except Exception:
                    pass
            raise
        finally:
            with self._registry_lock:
                if host is not None:
                    self._starting_hosts.discard(host)
                if spawned_server is not None:
                    self._starting_servers.discard(spawned_server)
                if starting_disk is not None:
                    self._starting_disks.discard(starting_disk)
                self._starting -= 1

    def reap_dead(self) -> list[str]:
        """Reap any registered sessions whose emulator process has already exited."""
        with self._registry_lock:
            candidates = list(self._sessions.values())

        reaped: list[str] = []
        for record in candidates:
            if record.closed or record.host.running:
                continue
            if not record.lock.acquire(blocking=False):
                continue
            try:
                if record.closed or record.host.running:
                    continue
                server = record.host._server
                code = getattr(server, "exit_code", None) if server is not None else None
                reason = (
                    f"process exited unexpectedly (status {code})"
                    if code is not None
                    else "process exited unexpectedly"
                )
                self._mark_dead_locked(record, reason)
                reaped.append(record.session_id)
            finally:
                record.lock.release()
        return reaped

    def list_sessions(self) -> list[dict[str, object]]:
        """List metadata for all active sessions."""
        self.reap_dead()
        now = time.monotonic()
        with self._registry_lock:
            records = list(self._sessions.values())
        return [record.summary(now=now) for record in records]

    def _lookup_active(self, session_id: str) -> SessionRecord:
        with self._registry_lock:
            record = self._sessions.get(session_id)
            if record is not None:
                return record
            if session_id in self._history:
                reason = self._history[session_id].dead_reason
                detail = f" ({reason})" if reason else ""
                raise SessionClosedError(f"session {session_id!r} is closed{detail}")
        raise SessionNotFoundError(f"unknown session_id: {session_id!r}")

    def execute(self, session_id: str, action: Callable[[SessionRecord], T]) -> T:
        """Run ``action(record)`` exclusively under the session's lock.

        Automatically updates ``last_activity`` and ``last_observation``. On
        transport/timeout errors, marks the session dead, reaps its process,
        and preserves its logs in session history.
        """
        record = self._lookup_active(session_id)
        with record.lock:
            if record.closed:
                reason = f" ({record.dead_reason})" if record.dead_reason else ""
                raise SessionClosedError(f"session {session_id!r} is closed{reason}")
            record.last_activity = time.monotonic()
            try:
                result = action(record)
            except NeoSTTransportError as error:
                self._mark_dead_locked(record, str(error))
                raise
            except BaseException as error:
                if record.host.server.closed:
                    self._mark_dead_locked(record, str(error))
                raise
            if isinstance(result, Observation):
                record.last_observation = result
            record.last_activity = time.monotonic()
            return result

    def _mark_dead_locked(self, record: SessionRecord, reason: str) -> None:
        """Must be called with ``record.lock`` held."""
        record.closed = True
        record.dead_reason = reason
        try:
            record.host.close()
        except Exception:
            pass
        with self._registry_lock:
            self._sessions.pop(record.session_id, None)
            self._record_history(record)

    def close_session(
        self,
        session_id: str,
        *,
        delete_artifacts: bool = False,
    ) -> dict[str, object]:
        """Cleanly close an active session and optionally remove its artifacts."""
        record = self._lookup_active(session_id)
        close_error: Exception | None = None
        with record.lock:
            if record.closed:
                raise SessionClosedError(f"session {session_id!r} is already closed")
            record.closed = True
            try:
                record.host.close()
            except NeoSTError as error:
                record.dead_reason = str(error)
                close_error = error
            finally:
                should_delete = delete_artifacts and close_error is None
                with self._registry_lock:
                    self._sessions.pop(session_id, None)
                    if should_delete:
                        self._forget_clones_under_locked(record.artifact_dir)
                    else:
                        self._record_history(record)

            if delete_artifacts and close_error is None:
                artifact_root = self._artifact_root_resolved()
                target = record.artifact_dir.resolve()
                if not target.is_relative_to(artifact_root) or target == artifact_root:
                    raise DiskGuardError(
                        f"refusing to delete directory outside artifact_root: {target}"
                    )
                if target.exists():
                    shutil.rmtree(target)

        if close_error is not None:
            raise close_error
        return {
            "session_id": session_id,
            "closed": True,
            "artifacts_deleted": delete_artifacts,
            "artifact_dir": str(record.artifact_dir),
        }

    def _forget_clones_under_locked(self, directory: Path) -> None:
        """Must be called with ``self._registry_lock`` held."""
        root = directory.resolve()
        to_remove = [
            path for path in self._cloned_images
            if path.is_relative_to(root)
        ]
        for path in to_remove:
            self._cloned_images.pop(path, None)

    def reap_idle(self, *, now: float | None = None) -> list[str]:
        """Close active sessions that have exceeded ``config.idle_timeout``."""
        if self.config.idle_timeout <= 0:
            return []
        current = time.monotonic() if now is None else now
        with self._registry_lock:
            candidates = list(self._sessions.values())

        reaped: list[str] = []
        for record in candidates:
            if current - record.last_activity < self.config.idle_timeout:
                continue
            if not record.lock.acquire(blocking=False):
                continue
            try:
                if record.closed or current - record.last_activity < self.config.idle_timeout:
                    continue
                record.closed = True
                record.dead_reason = "idle timeout"
                try:
                    record.host.close()
                except Exception:
                    pass
                with self._registry_lock:
                    self._sessions.pop(record.session_id, None)
                    self._record_history(record)
                reaped.append(record.session_id)
            finally:
                record.lock.release()
        return reaped

    def shutdown(self) -> None:
        """Stop the idle reaper and cleanly close every active or starting session."""
        with self._registry_lock:
            self._shutting_down = True
            records = list(self._sessions.values())
            starting_hosts = list(self._starting_hosts)
            starting_servers = list(self._starting_servers)
        self._shutdown_event.set()
        reaper = self._reaper_thread
        if reaper is not None and reaper is not threading.current_thread():
            reaper.join(timeout=2.0)
        for record in records:
            with record.lock:
                if record.closed:
                    continue
                record.closed = True
                record.dead_reason = "manager shutdown"
                try:
                    record.host.close()
                except Exception:
                    pass
                with self._registry_lock:
                    self._sessions.pop(record.session_id, None)
                    self._record_history(record)
        for host in starting_hosts:
            try:
                host.close()
            except Exception:
                pass
        for server in starting_servers:
            try:
                server._terminate()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Convenience session operations (enforcing bounds & keymap ergonomics)
    # ------------------------------------------------------------------

    def run_frames(
        self,
        session_id: str,
        count: int,
        *,
        timeout: float | None = None,
    ) -> Observation:
        if (isinstance(count, bool) or not isinstance(count, int) or
                not 0 <= count <= self.config.max_run_frames):
            raise ValueError(f"count must be 0..{self.config.max_run_frames}")
        return self.execute(
            session_id,
            lambda record: record.host.run_frames(count, timeout=timeout),
        )

    def _validate_step_bounds(
        self,
        *,
        step: int,
        max_frames: int,
        stable_steps: int | None = None,
        timeout: float | None = None,
    ) -> None:
        if (isinstance(step, bool) or not isinstance(step, int) or
                not 1 <= step <= self.config.max_run_frames):
            raise ValueError(f"step must be 1..{self.config.max_run_frames}")
        if stable_steps is not None:
            if isinstance(stable_steps, bool) or not isinstance(stable_steps, int) or stable_steps < 1:
                raise ValueError("stable_steps must be >= 1")
        if (isinstance(max_frames, bool) or not isinstance(max_frames, int) or
                not 0 <= max_frames <= self.config.max_run_frames):
            raise ValueError(f"max_frames must be 0..{self.config.max_run_frames}")
        if timeout is not None:
            if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or
                    not math.isfinite(timeout) or timeout <= 0):
                raise ValueError("timeout must be positive")

    @staticmethod
    def _budgeted_observe(
        record: SessionRecord, deadline: float | None
    ) -> Observation:
        if deadline is None:
            return record.host.server.observe()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out before initial observation")
        return record.host.server.observe(timeout=remaining)

    def _run_until_stable_locked(
        self,
        record: SessionRecord,
        *,
        step: int,
        stable_steps: int,
        max_frames: int,
        timeout: float | None,
    ) -> dict[str, object]:
        deadline = time.monotonic() + float(timeout) if timeout is not None else None
        start_obs = self._budgeted_observe(record, deadline)
        record.last_observation = start_obs
        remaining: float | None = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WaitTimeoutError(
                    f"run_until_stable timed out after 0 frames "
                    f"(frame={start_obs.frame}, screen={start_obs.screen})",
                    observation=start_obs,
                    initial_observation=start_obs,
                    frames_advanced=0,
                    wall_timeout=True,
                )
        try:
            obs = record.host.run_until_stable(
                step=step,
                stable_steps=stable_steps,
                max_frames=max_frames,
                timeout=remaining,
                initial=start_obs,
            )
        except WaitTimeoutError as error:
            record.last_observation = error.observation
            if error.wall_timeout:
                raise
            return {
                "stable": False,
                "frames_advanced": error.frames_advanced,
                **error.observation.to_dict(),
            }
        except TimeoutError as error:
            if "did not stabilize" not in str(error):
                raise
            obs = record.host.server.observe()
            record.last_observation = obs
            return {
                "stable": False,
                "frames_advanced": max(0, obs.frame - start_obs.frame),
                **obs.to_dict(),
            }
        record.last_observation = obs
        return {
            "stable": True,
            "frames_advanced": max(0, obs.frame - start_obs.frame),
            **obs.to_dict(),
        }

    def run_until_stable(
        self,
        session_id: str,
        *,
        step: int = 15,
        stable_steps: int = 2,
        max_frames: int = 2_000,
        timeout: float | None = None,
    ) -> dict[str, object]:
        """Advance in chunks until the framebuffer hash stabilizes or ``max_frames`` is reached."""
        self._validate_step_bounds(
            step=step, stable_steps=stable_steps, max_frames=max_frames, timeout=timeout
        )
        return self.execute(
            session_id,
            lambda record: self._run_until_stable_locked(
                record,
                step=step,
                stable_steps=stable_steps,
                max_frames=max_frames,
                timeout=timeout,
            ),
        )

    def _run_until_change_locked(
        self,
        record: SessionRecord,
        *,
        step: int,
        max_frames: int,
        timeout: float | None,
    ) -> dict[str, object]:
        deadline = time.monotonic() + float(timeout) if timeout is not None else None
        start_obs = self._budgeted_observe(record, deadline)
        record.last_observation = start_obs
        remaining: float | None = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WaitTimeoutError(
                    f"run_until_change timed out after 0 frames "
                    f"(frame={start_obs.frame}, screen={start_obs.screen})",
                    observation=start_obs,
                    initial_observation=start_obs,
                    frames_advanced=0,
                    wall_timeout=True,
                )
        try:
            obs = record.host.run_until_change(
                step=step,
                max_frames=max_frames,
                timeout=remaining,
                initial=start_obs,
            )
        except WaitTimeoutError as error:
            record.last_observation = error.observation
            if error.wall_timeout:
                raise
            return {
                "changed": False,
                "initial_screen": start_obs.screen,
                "frames_advanced": error.frames_advanced,
                **error.observation.to_dict(),
            }
        except TimeoutError as error:
            if "did not change" not in str(error):
                raise
            obs = record.host.server.observe()
            record.last_observation = obs
            return {
                "changed": False,
                "initial_screen": start_obs.screen,
                "frames_advanced": max(0, obs.frame - start_obs.frame),
                **obs.to_dict(),
            }
        record.last_observation = obs
        return {
            "changed": True,
            "initial_screen": start_obs.screen,
            "frames_advanced": max(0, obs.frame - start_obs.frame),
            **obs.to_dict(),
        }

    def run_until_change(
        self,
        session_id: str,
        *,
        step: int = 15,
        max_frames: int = 2_000,
        timeout: float | None = None,
    ) -> dict[str, object]:
        """Advance in chunks until the framebuffer hash changes or ``max_frames`` is reached."""
        self._validate_step_bounds(step=step, max_frames=max_frames, timeout=timeout)
        return self.execute(
            session_id,
            lambda record: self._run_until_change_locked(
                record,
                step=step,
                max_frames=max_frames,
                timeout=timeout,
            ),
        )

    def observe(self, session_id: str) -> Observation:
        return self.execute(session_id, lambda record: record.host.server.observe())

    def type_text(
        self,
        session_id: str,
        text: str,
        *,
        layout: str | None = None,
        key_frames: int = 1,
        gap_frames: int = 1,
    ) -> Observation:
        explicit_layout = normalize_layout(layout) if layout is not None else None
        return self.execute(
            session_id,
            lambda record: type_text(
                record.host.server,
                text,
                layout=explicit_layout if explicit_layout is not None else record.keyboard_layout,
                key_frames=key_frames,
                gap_frames=gap_frames,
            ),
        )

    def press_named_key(
        self,
        session_id: str,
        key: str,
        *,
        layout: str | None = None,
        frames: int = 1,
    ) -> Observation:
        explicit_layout = normalize_layout(layout) if layout is not None else None
        return self.execute(
            session_id,
            lambda record: send_events(
                record.host.server,
                [
                    parse_key(
                        key,
                        layout=explicit_layout if explicit_layout is not None else record.keyboard_layout,
                    )
                ],
                key_frames=frames,
                gap_frames=0,
            ),
        )

    def read_logs(
        self,
        session_id: str,
        *,
        stream: str = "diagnostics",
        tail_lines: int = 100,
    ) -> str:
        """Read ``diagnostics`` or ``protocol`` log for an active or closed session."""
        if stream not in ("diagnostics", "protocol"):
            raise ValueError("stream must be 'diagnostics' or 'protocol'")
        if isinstance(tail_lines, bool) or not isinstance(tail_lines, int) or tail_lines < 0:
            raise ValueError("tail_lines must be a non-negative integer")

        artifact_dir: Path | None = None
        with self._registry_lock:
            active = self._sessions.get(session_id)
            if active is not None:
                artifact_dir = active.artifact_dir
            elif session_id in self._history:
                artifact_dir = self._history[session_id].artifact_dir

        if artifact_dir is None:
            raise SessionNotFoundError(f"unknown session_id: {session_id!r}")

        log_path = artifact_dir / "server" / f"{stream}.log"
        if not log_path.is_file():
            return ""
        text = log_path.read_text(encoding="utf-8", errors="replace")
        if tail_lines == 0:
            return ""
        lines = text.splitlines()
        return "\n".join(lines[-tail_lines:])

    # ------------------------------------------------------------------
    # Disk image operations with strict cloned-image write guard
    # ------------------------------------------------------------------

    def create_ahdi_disk(
        self,
        destination: Path | str | None = None,
        *,
        size_mb: int = 8,
        label: str = "NEOSTHD",
        copy_files: Sequence[Path | str | tuple[Path | str, str]] | None = None,
    ) -> DiskImage:
        """Create a disposable Atari AHDI FAT16 disk image inside ``artifact_root``."""
        artifact_root = self._artifact_root_resolved()
        if destination is None:
            disks_dir = artifact_root / "disks"
            disks_dir.mkdir(parents=True, exist_ok=True)
            staging = create_output(None, parent=disks_dir, prefix="ahdi")
            dest_path = staging / "hd.img"
        else:
            dest_path = Path(destination).expanduser().resolve()
            if not dest_path.is_relative_to(artifact_root) or dest_path == artifact_root:
                raise DiskGuardError(
                    f"AHDI disk destination must reside inside artifact_root "
                    f"{artifact_root}: {destination}"
                )
            if dest_path.exists() or dest_path.is_symlink():
                raise FileExistsError(
                    f"AHDI disk destination already exists; choose a fresh path: {dest_path}"
                )

        image = DiskImage.create_ahdi_fat16(
            dest_path,
            size_mb=size_mb,
            label=label,
            copy_files=copy_files,
            overwrite=False,
        )
        resolved_dest = dest_path.resolve()
        with self._registry_lock:
            self._cloned_images[resolved_dest] = image
        return image

    def clone_disk(
        self,
        source: Path | str,
        destination: Path | str | None = None,
        *,
        partition_offset: int | None = None,
        require_paths: Sequence[str] = (),
    ) -> DiskImage:
        """Clone a source disk image into ``artifact_root`` and register it writable."""
        source_path = Path(source).expanduser()
        if not source_path.is_file():
            raise RuntimeError(f"source image not found: {source_path}")

        artifact_root = self._artifact_root_resolved()
        if destination is None:
            disks_dir = artifact_root / "disks"
            disks_dir.mkdir(parents=True, exist_ok=True)
            staging = create_output(None, parent=disks_dir, prefix="disk")
            dest_path = staging / source_path.name
        else:
            dest_path = Path(destination).expanduser().resolve()
            if not dest_path.is_relative_to(artifact_root) or dest_path == artifact_root:
                raise DiskGuardError(
                    f"cloned disk destination must reside inside artifact_root "
                    f"{artifact_root}: {destination}"
                )
            if dest_path.exists() or dest_path.is_symlink():
                raise FileExistsError(
                    f"cloned disk destination already exists; choose a fresh path: {dest_path}"
                )

        image = DiskImage.clone(
            source_path, dest_path, partition_offset=partition_offset, overwrite=False
        )
        if require_paths:
            try:
                image.require_paths(require_paths)
            except BaseException:
                dest_path.unlink(missing_ok=True)
                raise

        resolved_dest = dest_path.resolve()
        with self._registry_lock:
            self._cloned_images[resolved_dest] = image
        return image

    def _require_writable_disk(
        self, image_path: Path | str, *, partition_offset: int | None = None
    ) -> DiskImage:
        """Enforce strict write guard: only tracked clones inside artifact_root."""
        artifact_root = self._artifact_root_resolved()
        raw_path = Path(image_path).expanduser()
        resolved = raw_path.resolve()
        if not resolved.is_relative_to(artifact_root) or resolved == artifact_root:
            raise DiskGuardError(
                f"refusing to mutate disk outside artifact_root {artifact_root}: {image_path}"
            )
        with self._registry_lock:
            tracked = self._cloned_images.get(resolved)
            # Keep the disk reserved while its record remains in _sessions
            # (even during teardown) or in _starting_disks, until the child is reaped.
            mounted_by = [
                sid for sid, rec in self._sessions.items()
                if rec.cloned_disk == resolved
            ]
            starting = resolved in self._starting_disks
        if tracked is None:
            raise DiskGuardError(
                f"refusing to mutate untracked disk image (call clone_disk first): {image_path}"
            )
        if mounted_by or starting:
            raise DiskGuardError(
                f"refusing to mutate disk image while mounted by active or closing session(s) "
                f"{mounted_by}: {image_path}"
            )
        if not resolved.is_file():
            raise DiskGuardError(f"cloned disk image no longer exists: {resolved}")
        if resolved.stat().st_nlink > 1:
            raise DiskGuardError(
                f"refusing to mutate hardlinked disk image: {resolved}"
            )
        return DiskImage(
            resolved,
            partition_offset=partition_offset,
            cloned_from=tracked.cloned_from,
        )

    def disk_ls_info(
        self,
        image_path: Path | str,
        guest_path: str = "::/",
        *,
        partition_offset: int | None = None,
    ) -> tuple[Path, int, str]:
        """List files in a disk image (read-only) and return ``(path, effective_offset, listing)``."""
        path = Path(image_path).expanduser().resolve()
        if not path.is_file():
            raise RuntimeError(f"disk image not found: {path}")
        image = DiskImage(path, partition_offset=partition_offset)
        return path, image.partition_offset, image.list_dir(guest_path)

    def disk_ls(
        self,
        image_path: Path | str,
        guest_path: str = "::/",
        *,
        partition_offset: int | None = None,
    ) -> str:
        """List files in a disk image (read-only)."""
        _, _, listing = self.disk_ls_info(
            image_path, guest_path, partition_offset=partition_offset
        )
        return listing

    def disk_copy_out(
        self,
        image_path: Path | str,
        guest_path: str,
        local_path: Path | str,
        *,
        partition_offset: int | None = None,
    ) -> Path:
        """Extract a guest file from a disk image to an explicit file path."""
        path = Path(image_path).expanduser().resolve()
        if not path.is_file():
            raise RuntimeError(f"disk image not found: {path}")
        destination = Path(local_path).expanduser().resolve()
        if destination.is_dir():
            raise ValueError(
                f"local_path must be an explicit file path, not a directory: {destination}"
            )
        if destination == path or (destination.exists() and os.path.samefile(destination, path)):
            raise DiskGuardError(
                f"refusing to extract guest file onto the disk image itself: {destination}"
            )
        DiskImage(path, partition_offset=partition_offset).copy_out(guest_path, destination)
        return destination

    def disk_copy_in(
        self,
        image_path: Path | str,
        local_path: Path | str,
        guest_path: str,
        *,
        partition_offset: int | None = None,
    ) -> None:
        """Copy a host file into a tracked cloned disk image."""
        image = self._require_writable_disk(image_path, partition_offset=partition_offset)
        image.copy_in(Path(local_path).expanduser(), guest_path)

    def disk_mkdir(
        self,
        image_path: Path | str,
        guest_path: str,
        *,
        partition_offset: int | None = None,
    ) -> None:
        """Create a directory inside a tracked cloned disk image."""
        image = self._require_writable_disk(image_path, partition_offset=partition_offset)
        image.mkdir(guest_path)

    def disk_remove(
        self,
        image_path: Path | str,
        guest_path: str,
        *,
        tree: bool = False,
        partition_offset: int | None = None,
    ) -> None:
        """Remove a file or directory tree from a tracked cloned disk image."""
        image = self._require_writable_disk(image_path, partition_offset=partition_offset)
        image.remove(guest_path, tree=tree)
