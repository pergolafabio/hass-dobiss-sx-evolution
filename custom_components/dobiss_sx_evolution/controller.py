"""DOBISS controller - owns the CAN bus connection and dispatches updates."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.issue_registry import IssueSeverity

from .const import (
    CAN_ID_RX_STATE,
    CAN_ID_TX_STATE,
    CONF_DEVICE,
    CONF_HOST,
    CONF_INTERFACE,
    CONF_PORT,
    DEFAULT_BAUDRATE,
    DISCOVERY_TIMEOUT_S,
    DOMAIN,
    LIVENESS_TIMEOUT_S,
    MAX_CAN_BRIGHTNESS_TX,
)
from .protocol import (
    DUMP_REQUEST_FRAME,
    OUTPUTS_PER_MODULE,
    StateUpdate,
    build_mood_frame,
    build_state_frame,
    can_tx_to_rx,
    ha_to_can_brightness,
    parse_state_frame,
)

if TYPE_CHECKING:
    import can

_LOGGER = logging.getLogger(__name__)

RECONNECT_BACKOFF_INITIAL_S = 1.0
RECONNECT_BACKOFF_MAX_S = 60.0

# After all configured modules are seen, keep draining frames until the bus
# has been quiet for this many seconds.  DOBISS streams a tight burst after
# DUMP_REQUEST. 150 ms of silence reliably means the burst is over.
_DUMP_DRAIN_IDLE_S = 0.15

# Fast TCP reachability check - python-can's socketcand client busy-loops for
# 10s on a closed/unreachable port, spamming the log. We pre-check the socket
# so we surface OSError in ~2s and skip the noisy retry loop entirely.
_TCP_PRECHECK_TIMEOUT_S = 2.0

type OutputKey = tuple[str, int]


@dataclass(frozen=True)
class ShutterConfig:
    """A shutter mapped to a paired up/down output."""

    module: str
    up_output: int
    down_output: int


@dataclass(frozen=True)
class SocketcandConnection:
    """Socketcand (TCP) connection parameters."""

    host: str
    port: int
    interface: str

    @classmethod
    def from_config(cls, data: Mapping[str, Any]) -> SocketcandConnection:
        """Build from config entry data or user_input dict."""
        return cls(
            host=data.get(CONF_HOST, ""),
            port=data.get(CONF_PORT, 0),
            interface=data.get(CONF_INTERFACE, ""),
        )

    def make_bus(self) -> can.BusABC:
        """Open and return a python-can socketcand Bus. Executor thread only."""
        import can  # noqa: PLC0415

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(_TCP_PRECHECK_TIMEOUT_S)
            probe.connect((self.host, self.port))

        return can.Bus(
            interface="socketcand",
            channel=self.interface,
            host=self.host,
            port=self.port,
        )

    @property
    def description(self) -> str:
        """Human-readable connection description for error messages."""
        return f"{self.host}:{self.port}/{self.interface}"

    @property
    def repair_placeholders(self) -> dict[str, str]:
        """Translation placeholders for the cannot_connect repair issue."""
        return {"connection": self.description}


@dataclass(frozen=True)
class UsbConnection:
    """USB CAN adapter (serial) connection parameters."""

    device: str
    baudrate: int
    can_interface: str

    @classmethod
    def from_config(cls, data: Mapping[str, Any]) -> UsbConnection:
        """Build from config entry data or user_input dict."""
        return cls(
            device=data.get(CONF_DEVICE, ""),
            baudrate=DEFAULT_BAUDRATE,
            can_interface="slcan",
        )

    def make_bus(self) -> can.BusABC:
        """Open and return a python-can USB Bus. Executor thread only."""
        import can  # noqa: PLC0415

        kwargs: dict[str, Any] = (
            {"tty_baudrate": self.baudrate}
            if self.can_interface == "slcan"
            else {"baudrate": self.baudrate}
        )
        return can.Bus(interface=self.can_interface, channel=self.device, **kwargs)

    @property
    def description(self) -> str:
        """Human-readable connection description for error messages."""
        return f"{self.device}@{self.baudrate}baud"

    @property
    def repair_placeholders(self) -> dict[str, str]:
        """Translation placeholders for the cannot_connect repair issue."""
        return {"connection": self.description}


type ConnectionConfig = SocketcandConnection | UsbConnection


class DobissController:
    """Owns the CAN bus, runs the read loop, and applies state writes."""

    def __init__(
        self,
        hass: HomeAssistant,
        connection: ConnectionConfig,
        lights: list[OutputKey],
        dimmers: set[OutputKey],
        shutters: list[ShutterConfig],
        switches: list[OutputKey] | None = None,
        entry_id: str = "",
    ) -> None:
        """Initialize the controller."""
        self.hass = hass
        self.connection = connection
        self.lights = lights
        self.dimmers = dimmers
        self.shutters = shutters
        self.switches = switches or []
        self.modules: list[str] = sorted(
            {m for m, _ in (*lights, *dimmers, *self.switches)}
            | {s.module for s in shutters}
        )
        self.states: dict[OutputKey, int] = {}
        self.reconnect_count: int = 0
        self._entry_id: str = entry_id
        self._issue_id: str = f"cannot_connect_{entry_id}"
        self._bus: can.BusABC | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[OutputKey, int], None]] = []
        self._repair_issue_active: bool = False
        # Set by async_refresh_and_settle while it is waiting, and fired from
        # _ingest_message on every valid inbound frame (before the state-match
        # filter).  This lets the refresh detect the response burst even when
        # the fresh values match the cache and would otherwise fire no
        # state-change listeners.
        self._frame_arrival: asyncio.Event | None = None
        # Serialises concurrent async_refresh_and_settle calls so the second
        # caller does not overwrite the first caller's event.
        self._refresh_lock: asyncio.Lock = asyncio.Lock()
        # Reader/notifier created once during setup and reused by _read_frames
        # so there is never a gap (or a blocking notifier.stop()) between
        # discovery and the running read loop.
        self._reader: can.AsyncBufferedReader | None = None
        self._notifier: can.Notifier | None = None

    @property
    def is_bus_connected(self) -> bool:
        """Return True when the CAN bus connection is open."""
        return self._bus is not None

    def dimmable(self, key: OutputKey) -> bool:
        """Return whether this output is configured as a dimmer."""
        return key in self.dimmers

    @callback
    def async_add_listener(
        self, listener: Callable[[OutputKey, int], None]
    ) -> Callable[[], None]:
        """Register a callback fired on each state update. Returns a remover."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            self._listeners.remove(listener)

        return _remove

    async def async_setup(self) -> None:
        """Open the bus, request a state dump, then start the read loop.

        Notifier/reader are created once and reused by discovery and the
        read loop so no frames are lost between phases and notifier.stop()
        (which joins a reader thread) is never called on the hot path.
        """
        await self._open_bus()
        await self._setup_notifier()
        await self._collect_initial_state()
        self._reader_task = self.hass.async_create_background_task(
            self._read_loop(), f"dobiss_sx_evolution[{self.connection.description}]"
        )

    async def _teardown_notifier(self) -> None:
        """Stop and discard the current notifier (executor so join doesn't block)."""
        if self._notifier is not None:
            notifier = self._notifier
            self._notifier = None
            self._reader = None
            try:
                await self.hass.async_add_executor_job(notifier.stop)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error stopping notifier", exc_info=True)

    async def _setup_notifier(self) -> None:
        """Create a fresh AsyncBufferedReader/Notifier for the current bus."""
        import can  # noqa: PLC0415

        if self._bus is None:
            return
        if self._notifier is not None:
            await self._teardown_notifier()
        reader = can.AsyncBufferedReader()
        notifier = can.Notifier(
            self._bus,
            [reader],
            timeout=0.1,
            loop=asyncio.get_running_loop(),
        )
        self._reader = reader
        self._notifier = notifier

    async def _open_bus(self) -> None:
        """(Re-)open the CAN bus, closing the old one if any."""
        # Tear down notifier first so its reader-thread exits before bus swap.
        await self._teardown_notifier()
        if self._bus is not None:
            old = self._bus
            self._bus = None
            try:
                await self.hass.async_add_executor_job(old.shutdown)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error closing stale bus", exc_info=True)

        fut = self.hass.async_add_executor_job(self.connection.make_bus)
        try:
            self._bus = await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                orphan = fut.result()
                with contextlib.suppress(Exception):
                    orphan.shutdown()
            raise

    async def async_shutdown(self) -> None:
        """Cancel the reader and close the bus."""
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        # Stop the notifier via the executor so that the reader-thread join
        # doesn't block the event loop.
        await self._teardown_notifier()
        if self._bus is not None:
            bus = self._bus
            self._bus = None
            try:
                await self.hass.async_add_executor_job(bus.shutdown)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error closing bus during shutdown", exc_info=True)

    async def async_turn_on(
        self, key: OutputKey, brightness: int | None = None
    ) -> None:
        """Send an ON write. brightness is HA-scaled (0-255) for dimmable outputs."""
        module, output = key
        if self.dimmable(key):
            if brightness is not None:
                value = ha_to_can_brightness(brightness)
            else:
                value = MAX_CAN_BRIGHTNESS_TX
        else:
            value = 1
        await self._send_state(module, output, value)
        self._apply_local(key, can_tx_to_rx(value) if self.dimmable(key) else value)

    async def async_turn_off(self, key: OutputKey) -> None:
        """Send an OFF write."""
        module, output = key
        await self._send_state(module, output, 0)
        self._apply_local(key, 0)

    async def async_open_shutter(self, shutter: ShutterConfig) -> None:
        """Drive the shutter up. Active while up_output > 0."""
        await self._send_state(shutter.module, shutter.up_output, 1)
        self._apply_local((shutter.module, shutter.up_output), 1)
        self._apply_local((shutter.module, shutter.down_output), 0)

    async def async_close_shutter(self, shutter: ShutterConfig) -> None:
        """Drive the shutter down. Active while down_output > 0."""
        await self._send_state(shutter.module, shutter.down_output, 1)
        self._apply_local((shutter.module, shutter.down_output), 1)
        self._apply_local((shutter.module, shutter.up_output), 0)

    async def async_stop_shutter(self, shutter: ShutterConfig) -> None:
        """Stop the shutter. Protocol stops by clearing the up_output."""
        await self._send_state(shutter.module, shutter.up_output, 0)
        self._apply_local((shutter.module, shutter.up_output), 0)
        self._apply_local((shutter.module, shutter.down_output), 0)

    async def async_activate_mood(self, mood_number: int) -> None:
        """Send a mood activation frame. Fire-and-forget."""
        frame = build_mood_frame(mood_number)
        if frame is None:
            raise RuntimeError(f"Invalid mood number {mood_number}")
        await self._send_frame(*frame)

    async def async_request_dump(self) -> None:
        """Send a state-dump request to the bus (triggers a full status refresh)."""
        await self._send_frame(*DUMP_REQUEST_FRAME)

    async def async_refresh_and_settle(
        self,
        idle: float = _DUMP_DRAIN_IDLE_S,
        timeout: float = DISCOVERY_TIMEOUT_S,
    ) -> None:
        """Dump state and drain until `idle` seconds of silence (max `timeout`).

        Watches _frame_arrival, not the state-change chain: DOBISS often
        replies with unchanged values so no listener would fire.
        """
        if self._bus is None:
            return
        async with self._refresh_lock:
            await self._refresh_and_settle_locked(idle, timeout)

    async def _refresh_and_settle_locked(self, idle: float, timeout: float) -> None:
        if self._bus is None:
            return
        loop = asyncio.get_running_loop()
        arrival = asyncio.Event()
        self._frame_arrival = arrival
        try:
            await self._send_frame(*DUMP_REQUEST_FRAME)
            deadline = loop.time() + timeout
            try:
                await asyncio.wait_for(arrival.wait(), timeout=timeout)
            except TimeoutError:
                _LOGGER.warning(
                    "State refresh saw no response within %.1fs, "
                    "state cache may be stale",
                    timeout,
                )
                return
            while True:
                arrival.clear()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return
                try:
                    await asyncio.wait_for(arrival.wait(), timeout=min(idle, remaining))
                except TimeoutError:
                    return
        finally:
            self._frame_arrival = None

    async def _send_state(self, module: str, output: int, value: int) -> None:
        frame = build_state_frame(module, output, value)
        if frame is None:
            raise RuntimeError(f"Invalid output address {module}:{output}")
        await self._send_frame(*frame)

    async def _send_frame(self, can_id: int, data: bytes) -> None:
        import can  # noqa: PLC0415

        if self._bus is None:
            raise RuntimeError("Bus not connected")
        msg = can.Message(arbitration_id=can_id, data=data, is_extended_id=True)
        await self.hass.async_add_executor_job(self._bus.send, msg)

    @callback
    def _apply_local(self, key: OutputKey, value: int) -> None:
        """Update local cache and fan out to listeners (optimistic)."""
        self.states[key] = value
        for listener in list(self._listeners):
            try:
                listener(key, value)
            except Exception:
                _LOGGER.exception("Listener %s failed for %s=%s", listener, key, value)

    async def _collect_initial_state(self) -> None:
        """Dump-request and drain until every configured module has been seen
        and the bus is quiet for _DUMP_DRAIN_IDLE_S. Hard-capped by DISCOVERY_TIMEOUT_S.
        """
        if self._bus is None or self._reader is None:
            return
        configured_modules: set[str] = set(self.modules)
        await self._send_frame(*DUMP_REQUEST_FRAME)

        reader = self._reader
        loop = asyncio.get_running_loop()
        seen_modules: set[str] = set()
        deadline = loop.time() + DISCOVERY_TIMEOUT_S

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            # After all modules seen, switch to short idle-drain window.
            timeout = (
                _DUMP_DRAIN_IDLE_S if seen_modules >= configured_modules else remaining
            )
            try:
                msg = await asyncio.wait_for(
                    reader.get_message(), timeout=min(timeout, remaining)
                )
            except TimeoutError:
                break
            parsed = self._ingest_message(msg)
            if parsed is not None and parsed.module in configured_modules:
                seen_modules.add(parsed.module)

        if seen_modules != configured_modules:
            missing = configured_modules - seen_modules
            _LOGGER.warning(
                "Discovery saw %d/%d modules (%d total outputs in state cache), "
                "missing modules: %s",
                len(seen_modules),
                len(configured_modules),
                len(self.states),
                sorted(missing),
            )

    @callback
    def _raise_repair_issue(self) -> None:
        """Create the repair issue and start reauth when the bus is persistently lost."""
        if self._repair_issue_active:
            return
        self._repair_issue_active = True

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            is_persistent=False,
            learn_more_url="https://github.com/DaanVervacke/hass-dobiss-sx-evolution",
            severity=IssueSeverity.ERROR,
            translation_key="cannot_connect",
            translation_placeholders=self.connection.repair_placeholders,
        )

        # HA deduplicates in-progress reauth flows, safe to call while one is active.
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is not None:
            entry.async_start_reauth(self.hass)

    @callback
    def _clear_repair_issue(self) -> None:
        """Delete the repair issue once the CAN bus reconnects."""
        if not self._repair_issue_active:
            return
        self._repair_issue_active = False
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    async def _read_loop(self) -> None:
        """Ingest frames, reconnect with backoff, re-dump on recovery."""
        backoff = RECONNECT_BACKOFF_INITIAL_S
        while True:
            try:
                await self._read_frames()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.warning(
                    "CAN read loop failed - reconnecting in %.1fs",
                    backoff,
                    exc_info=True,
                )

            await asyncio.sleep(backoff)
            try:
                await self._open_bus()
                # Re-create notifier before the dump so echoed frames are
                # captured from the first byte.
                await self._setup_notifier()
                # Re-seed the cache: state may have drifted while we were deaf.
                await self._send_frame(*DUMP_REQUEST_FRAME)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                new_backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX_S)
                _LOGGER.warning(
                    "CAN reconnect failed - retrying in %.1fs",
                    new_backoff,
                    exc_info=True,
                )
                if new_backoff >= RECONNECT_BACKOFF_MAX_S:
                    # Ceiling hit: surface a repair issue.
                    self._raise_repair_issue()
                backoff = new_backoff
                continue

            self.reconnect_count += 1
            _LOGGER.info("CAN bus reconnected, state-dump requested")
            self._clear_repair_issue()
            backoff = RECONNECT_BACKOFF_INITIAL_S

    async def _read_frames(self) -> None:
        """Inner reader; uses the shared reader/notifier so no frames are lost."""
        if self._bus is None:
            raise RuntimeError("Bus not connected")

        # Defensive fallback if reader/notifier were somehow torn down.
        if self._reader is None or self._notifier is None:
            await self._setup_notifier()
        if self._reader is None:
            raise RuntimeError("Could not create reader, bus unavailable")
        reader = self._reader

        try:
            while True:
                try:
                    msg = await asyncio.wait_for(
                        reader.get_message(), timeout=LIVENESS_TIMEOUT_S
                    )
                except TimeoutError:
                    raise RuntimeError(
                        f"No CAN frames received for {LIVENESS_TIMEOUT_S}s"
                    ) from None
                self._ingest_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Clean slate for the reconnect path.
            await self._teardown_notifier()
            raise

    @callback
    def _ingest_message(self, msg: can.Message) -> StateUpdate | None:
        """Parse an inbound frame and update the state cache.

        DOBISS broadcasts every state on 0x100FF00 (dumps + wall-switch
        presses). Our writes on 0x800102 may echo back via SocketCAN
        loopback and are dropped.
        """
        if msg.arbitration_id == CAN_ID_TX_STATE:
            return None
        if msg.arbitration_id != CAN_ID_RX_STATE:
            return None
        update = parse_state_frame(bytes(msg.data))
        if update is None or update.module not in self.modules:
            return None
        if update.output < 1 or update.output > OUTPUTS_PER_MODULE:
            return None
        # Signal arrival BEFORE the state-match filter so a refresh waiter
        # settles even when the dump matches the cache.
        if self._frame_arrival is not None:
            self._frame_arrival.set()
        key = (update.module, update.output)
        if self.states.get(key) == update.state:
            return update
        self._apply_local(key, update.state)
        return update
