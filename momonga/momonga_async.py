import asyncio
import collections
import contextlib
import datetime
import logging
import time

from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import AsyncGenerator, Callable, Iterable
from types import TracebackType
from typing import Any, Self, TypeVar

from .momonga import Momonga
from .momonga_echonet_enum import EchonetPropertyCode
from .momonga_exception import MomongaRuntimeError
from .momonga_session_manager import require_count
from .momonga_sk_wrapper import DEFAULT_SKSENDTO_SEC

logger = logging.getLogger(__name__)

_Result = TypeVar('_Result')

_NOTIFICATION_POLL = 1

_DEFAULT_MAX_WORKERS = 4

# one to run the call, one so a call nobody is waiting for any more cannot keep
# the next one from starting
_RESERVED_WORKERS = 2

# notifications taken off the meter by reads that were cancelled, held for
# whoever reads next; past this the oldest is dropped with a warning
_ORPHAN_LIMIT = 32


class AsyncMomonga:
    """Momonga with an asyncio interface.

    Every call hands the synchronous library to a thread, so the event loop is
    never blocked. Use it as an async context manager, or await open() and
    close() yourself.

        async with AsyncMomonga(rbid, pwd, dev) as mo:
            print(await mo.get_instantaneous_power())

    Readings, failure groups and None where the meter reports no data are all
    as they are on Momonga. Notifications come one at a time from
    get_notification(), or as a stream from notifications().
    """
    def __init__(self,
                 rbid: str,
                 pwd: str,
                 dev: str,
                 baudrate: int = 115200,
                 reset_dev: bool = True,
                 reopen_delays: Iterable[float] | Callable[[], Iterable[float]] | None = None,
                 max_workers: int = _DEFAULT_MAX_WORKERS,
                 scan_retries: int = 3,
                 join_retries: int = 3,
                 sksendto_sec: int = DEFAULT_SKSENDTO_SEC,
                 ) -> None:
        require_count('max_workers', max_workers)
        self._sync = Momonga(rbid, pwd, dev, baudrate, reset_dev, reopen_delays,
                             scan_retries, join_retries, sksendto_sec)
        self._orphaned: collections.deque[tuple[Momonga.Notification, Any]] = collections.deque()
        self._executor = ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix='momonga')
        self._notif_executor = ThreadPoolExecutor(max_workers=_RESERVED_WORKERS,
                                                  thread_name_prefix='momonga-notif')
        self._life_executor = ThreadPoolExecutor(max_workers=_RESERVED_WORKERS,
                                                 thread_name_prefix='momonga-life')
        # of its own: what it has to end may be what fills the one above
        self._close_executor = ThreadPoolExecutor(max_workers=_RESERVED_WORKERS,
                                                  thread_name_prefix='momonga-close')

    def _run(self,
             fn: Callable[..., _Result],
             *args: Any,
             executor: ThreadPoolExecutor | None = None,
             ) -> asyncio.Future[_Result]:
        loop = asyncio.get_running_loop()
        local = self._sync._local       # pyright: ignore[reportPrivateUsage]
        life = self._sync._life         # pyright: ignore[reportPrivateUsage]

        def call() -> _Result:
            # it belongs to the life it was asked for in, not to the one a worker
            # comes free in: whatever close() ended does not open the session again
            # from the queue
            local.life = life
            try:
                return fn(*args)
            finally:
                local.life = None

        try:
            return loop.run_in_executor(executor or self._executor, call)
        except RuntimeError as e:
            raise MomongaRuntimeError('Momonga is not open.') from e

    @property
    def xmit_retries(self) -> int:
        """How many times one request may be sent, the first time included.

        Running out raises MomongaNeedToReopen.
        """
        return self._sync.xmit_retries

    @xmit_retries.setter
    def xmit_retries(self, value: int) -> None:
        self._sync.xmit_retries = value

    @property
    def recv_timeout(self) -> int | float | None:
        """Seconds to wait for an answer before sending the request again.

        None waits as long as the specification asks a controller to: 20
        seconds, or 60 for more than one property or for a history. Multiplied
        by xmit_retries, this is roughly how long a silent meter is waited on,
        not counting time spent waiting to transmit, which xmit_timeout bounds.
        """
        return self._sync.recv_timeout

    @recv_timeout.setter
    def recv_timeout(self, value: int | float | None) -> None:
        self._sync.recv_timeout = value

    @property
    def xmit_timeout(self) -> int | float:
        """Seconds one request may spend waiting to transmit.

        The time the module takes to accept the packet counts too, so zero sends
        nothing and fails every request. The longest wait the gate itself will run
        is 3600. Exceeding it raises MomongaXmitTimeout, which reopen_delays
        covers. The allowance is for the whole request, not for each retry.
        """
        return self._sync.xmit_timeout

    @xmit_timeout.setter
    def xmit_timeout(self, value: int | float) -> None:
        self._sync.xmit_timeout = value

    @property
    def internal_xmit_interval(self) -> int | float:
        """Seconds to leave between transmissions of its own.

        Used inside open(), and before sending again when the module reports that
        a transmission failed. Not used when a request is repeated because the
        meter did not answer.
        """
        return self._sync.internal_xmit_interval

    @internal_xmit_interval.setter
    def internal_xmit_interval(self, value: int | float) -> None:
        self._sync.internal_xmit_interval = value

    @property
    def is_open(self) -> bool:
        """Whether a session is up.

        False while reopen() is rebuilding one, and True until then even if the
        session has been lost: a request that failed does not change it.
        """
        return self._sync.is_open

    @property
    def energy_unit(self) -> int | float:
        """The unit the meter counts energy in, as a multiple of one kWh.

        Read when the session opens, and already applied to the cumulative
        energy readings. Instantaneous power and current are not counted in
        it and are returned as they come.
        """
        return self._sync.energy_unit

    @property
    def energy_coefficient(self) -> int:
        """The coefficient the meter's raw energy counts carry.

        Read when the session opens, and already applied to the cumulative
        energy readings, which are the only ones it bears on.
        """
        return self._sync.energy_coefficient

    @property
    def lqi(self) -> int | None:
        """Link quality of the last frame from the meter, 0 to 255.

        None before the first frame of a session. open() itself gets a few, so it
        is set by the time that returns. BP35A1 and UDG-1-WSNE do not report it, so it stays None
        there.
        """
        return self._sync.lqi

    @property
    def rssi(self) -> float | None:
        """Received power of the last frame from the meter, in dBm.

        Worked out from lqi as 0.275 x lqi - 104.27, so it is None whenever lqi
        is. The formula is ROHM's and has not been checked on modules of other
        makers.
        """
        return self._sync.rssi

    async def __aenter__(self) -> Self:
        try:
            await self._run(self._sync.open, executor=self._life_executor)
        except asyncio.CancelledError:
            # __aexit__ is not called for a block that was never entered, and the
            # thread opening the session would go on to leave it open
            rest = self._sync._begin_closing()  # pyright: ignore[reportPrivateUsage]
            await asyncio.shield(self._run(self._close_quietly, rest, executor=self._close_executor))
            raise
        return self

    def _close_quietly(self, rest: Callable[[], None]) -> None:
        try:
            self._sync._finish_closing(rest)    # pyright: ignore[reportPrivateUsage]
        except Exception as e:
            logger.warning('Failed to close the session whose opening was cancelled. %s: %s',
                           type(e).__name__, e)

    async def __aexit__(self,
                        exc_type: type[BaseException] | None,
                        exc_val: BaseException | None,
                        exc_tb: TracebackType | None) -> None:
        try:
            try:
                await self.close()
            except Exception:
                if exc_val is None:
                    raise
                logger.warning('Failed to close the session while %s was propagating. '
                               'Keeping the original exception.',
                               exc_val.__class__.__name__, exc_info=True)
        finally:
            self._executor.shutdown(wait=False)
            self._notif_executor.shutdown(wait=False)
            self._life_executor.shutdown(wait=False)
            self._close_executor.shutdown(wait=False)

    async def open(self) -> Self:
        await self._run(self._sync.open, executor=self._life_executor)
        return self

    async def close(self) -> None:
        # here and not in the worker: if that is late, somebody may have opened
        # the next session by then
        rest = self._sync._begin_closing()      # pyright: ignore[reportPrivateUsage]
        finish = self._sync._finish_closing     # pyright: ignore[reportPrivateUsage]
        loop, done = asyncio.get_running_loop(), asyncio.Event()

        def wake_up(_: Future[None]) -> None:
            with contextlib.suppress(RuntimeError):  # the loop did not wait for it
                loop.call_soon_threadsafe(done.set)

        try:
            closing = self._close_executor.submit(finish, rest)
        except RuntimeError as e:
            raise MomongaRuntimeError('Momonga is not open.') from e
        closing.add_done_callback(wake_up)
        try:
            await done.wait()
        except asyncio.CancelledError:
            # it goes on without us, and maybe without the loop
            closing.add_done_callback(self._report_late_failure)
            raise
        closing.result()

    @staticmethod
    def _report_late_failure(closing: Future[None]) -> None:
        if not closing.cancelled() and (e := closing.exception()) is not None:
            logger.warning('Failed to close the session after the wait for it was'
                           ' cancelled. %s: %s', type(e).__name__, e)

    async def reopen(self) -> None:
        await self._run(self._sync.reopen, executor=self._life_executor)

    async def get_notification(self,
                               timeout: int | float | None = None,
                               ) -> Momonga.Notification | None:
        """Take one notification the meter sent of its own accord.

        Waits up to timeout seconds, or until one arrives when timeout is None,
        and returns None if the wait runs out. Unlike the one in Momonga it waits
        on past a frame that could not be made out, and if the session ends under
        the wait it raises: MomongaRuntimeError after close(), MomongaNeedToReopen
        if the session was lost.

        An INFC is answered for you when it arrives, whether or not anybody is
        reading.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            # every time round: a read that was given up on may be taking the
            # notification this one is waiting for
            while self._orphaned:
                held, session = self._orphaned.popleft()
                if self._sync.is_open and self._sync.session_manager is session:
                    return held

            poll: int | float = _NOTIFICATION_POLL
            if deadline is not None:
                poll = min(poll, max(0.0, deadline - time.monotonic()))
            reading: asyncio.Future[Momonga.Notification | None] = self._run(
                self._sync.get_notification, poll, executor=self._notif_executor)
            try:
                notif = await asyncio.shield(reading)
            except asyncio.CancelledError:
                reading.add_done_callback(self._keep_what_was_read)
                raise
            if notif is not None:
                return notif
            if deadline is not None and time.monotonic() >= deadline:
                return None

    def _keep_what_was_read(self, reading: asyncio.Future[Any]) -> None:
        if reading.cancelled() or reading.exception() is not None:
            return
        notif = reading.result()
        if notif is None:
            return

        if len(self._orphaned) >= _ORPHAN_LIMIT:
            self._orphaned.popleft()
            logger.warning('Dropping the oldest of %d notifications held for reads'
                           ' that were cancelled. Nobody is reading them.',
                           _ORPHAN_LIMIT)
        self._orphaned.append((notif, self._sync.session_manager))

    async def notifications(self,
                            timeout: int | float = 60,
                            ) -> AsyncGenerator[Momonga.Notification, None]:
        """Yield notifications the meter sends of its own accord, as they arrive.

        timeout bounds each individual wait, not the stream: a wait that runs out
        yields nothing and the next one begins. It does not end by itself: break
        out of the loop, or have it raise what get_notification() raises when the
        session ends.
        """
        while True:
            notif = await self.get_notification(timeout=timeout)
            if notif is not None:
                yield notif

    async def get_operation_status(self) -> bool | None:
        return await self._run(self._sync.get_operation_status)

    async def get_installation_location(self) -> str:
        return await self._run(self._sync.get_installation_location)

    async def get_standard_version(self) -> str:
        return await self._run(self._sync.get_standard_version)

    async def get_fault_status(self) -> bool | None:
        return await self._run(self._sync.get_fault_status)

    async def get_manufacturer_code(self) -> bytes:
        return await self._run(self._sync.get_manufacturer_code)

    async def get_serial_number(self) -> str:
        return await self._run(self._sync.get_serial_number)

    async def get_current_time_setting(self) -> datetime.time:
        return await self._run(self._sync.get_current_time_setting)

    async def get_current_date_setting(self) -> datetime.date:
        return await self._run(self._sync.get_current_date_setting)

    async def get_properties_for_status_notification(self) -> set[EchonetPropertyCode | int]:
        return await self._run(self._sync.get_properties_for_status_notification)

    async def get_properties_to_set_values(self) -> set[EchonetPropertyCode | int]:
        return await self._run(self._sync.get_properties_to_set_values)

    async def get_properties_to_get_values(self) -> set[EchonetPropertyCode | int]:
        return await self._run(self._sync.get_properties_to_get_values)

    async def get_route_b_id(self) -> dict[str, bytes]:
        return await self._run(self._sync.get_route_b_id)

    async def get_one_minute_measured_cumulative_energy(
            self,
    ) -> dict[str, datetime.datetime | dict[str, int | float | None]]:
        return await self._run(self._sync.get_one_minute_measured_cumulative_energy)

    async def get_coefficient_for_cumulative_energy(self) -> int:
        return await self._run(self._sync.get_coefficient_for_cumulative_energy)

    async def get_number_of_effective_digits_for_cumulative_energy(self) -> int:
        return await self._run(self._sync.get_number_of_effective_digits_for_cumulative_energy)

    async def get_measured_cumulative_energy(self,
                                             reverse: bool = False,
                                             ) -> int | float | None:
        return await self._run(self._sync.get_measured_cumulative_energy, reverse)

    async def get_unit_for_cumulative_energy(self) -> int | float:
        return await self._run(self._sync.get_unit_for_cumulative_energy)

    async def get_historical_cumulative_energy_1(
            self,
            day: int = 0,
            reverse: bool = False,
    ) -> list[dict[str, datetime.datetime | int | float | None]]:
        return await self._run(self._sync.get_historical_cumulative_energy_1, day, reverse)

    async def set_day_for_historical_data_1(self, day: int = 0) -> None:
        await self._run(self._sync.set_day_for_historical_data_1, day)

    async def get_day_for_historical_data_1(self) -> int | None:
        return await self._run(self._sync.get_day_for_historical_data_1)

    async def get_instantaneous_power(self) -> int | None:
        return await self._run(self._sync.get_instantaneous_power)

    async def get_instantaneous_current(self) -> dict[str, float | None]:
        return await self._run(self._sync.get_instantaneous_current)

    async def get_cumulative_energy_measured_at_fixed_time(
            self,
            reverse: bool = False,
    ) -> dict[str, datetime.datetime | int | float | None]:
        return await self._run(self._sync.get_cumulative_energy_measured_at_fixed_time, reverse)

    async def get_historical_cumulative_energy_2(
            self,
            timestamp: datetime.datetime | None = None,
            num_of_data_points: int = 12,
    ) -> list[dict[str, datetime.datetime | None | dict[str, int | float | None]]]:
        return await self._run(
            self._sync.get_historical_cumulative_energy_2, timestamp, num_of_data_points)

    async def set_time_for_historical_data_2(self,
                                             timestamp: datetime.datetime,
                                             num_of_data_points: int = 12,
                                             ) -> None:
        await self._run(self._sync.set_time_for_historical_data_2, timestamp, num_of_data_points)

    async def get_time_for_historical_data_2(self) -> dict[str, datetime.datetime | None | int]:
        return await self._run(self._sync.get_time_for_historical_data_2)

    async def get_historical_cumulative_energy_3(
            self,
            timestamp: datetime.datetime | None = None,
            num_of_data_points: int = 10,
    ) -> list[dict[str, datetime.datetime | None | dict[str, int | float | None]]]:
        return await self._run(
            self._sync.get_historical_cumulative_energy_3, timestamp, num_of_data_points)

    async def set_time_for_historical_data_3(self,
                                             timestamp: datetime.datetime,
                                             num_of_data_points: int = 10,
                                             ) -> None:
        await self._run(self._sync.set_time_for_historical_data_3, timestamp, num_of_data_points)

    async def get_time_for_historical_data_3(self) -> dict[str, datetime.datetime | None | int]:
        return await self._run(self._sync.get_time_for_historical_data_3)

    async def request_to_set(self,
                             day_for_historical_data_1: Momonga.DayForHistoricalData1 | None = None,
                             time_for_historical_data_2: Momonga.TimeForHistoricalData2 | None = None,
                             time_for_historical_data_3: Momonga.TimeForHistoricalData3 | None = None,
                             ) -> None:
        await self._run(self._sync.request_to_set,
                                day_for_historical_data_1,
                                time_for_historical_data_2,
                                time_for_historical_data_3)

    async def request_to_get(self,
                             properties: set[EchonetPropertyCode],
                             ) -> dict[EchonetPropertyCode | int, Any]:
        return await self._run(self._sync.request_to_get, properties)


def _inherit_docstrings() -> None:
    for name, method in vars(AsyncMomonga).items():
        if name.startswith('_') or isinstance(method, property):
            continue
        if getattr(method, '__doc__', None) is not None:
            continue
        counterpart = getattr(Momonga, name, None)
        if counterpart is not None:
            method.__doc__ = counterpart.__doc__


_inherit_docstrings()
