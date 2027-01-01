import datetime
import builtins
import collections
import contextlib
import itertools
import logging
import math
import queue
import threading
import time

from collections.abc import Callable, Generator, Iterable, Iterator
from types import TracebackType
from typing import TypedDict, Any, Self, TypeVar

from .momonga_echonet_data import (EchonetProperty,
                                   EchonetPropertyWithData,
                                   EchonetDataParser,
                                   EchonetDataBuilder,
                                   PARSER_MAP,
                                   ENERGY_PARSERS,
                                   now_in_japan)
from .momonga_echonet_enum import (EchonetServiceCode, EchonetPropertyCode,
                                   ECHONET_LITE_EHD, ECHONET_LITE_PORT,
                                   ECHONET_EHD_SLICE, ECHONET_TID_SLICE,
                                   ECHONET_SEOJ_SLICE, ECHONET_DEOJ_SLICE,
                                   ECHONET_ESV_OFFSET, ECHONET_OPC_OFFSET,
                                   SMART_METER_EOJ, CONTROLLER_EOJ)
from .momonga_exception import (MomongaError,
                                MomongaResponseNotExpected,
                                MomongaResponseNotPossible,
                                MomongaNeedToReopen,
                                MomongaSkCommandCancelled,
                                MomongaValueError,
                                MomongaRuntimeError)
from .momonga_response import SkEventNum, SkTxResult, SkParsedEvent, SkParsedRxUdp
from .momonga_session_manager import (GATE_WAIT_LIMIT, require_count,
                                      MomongaSessionManager,
                                      SESSION_ENDED)
from .momonga_sk_wrapper import DEFAULT_SKSENDTO_SEC

_Parsed = TypeVar('_Parsed')

logger = logging.getLogger(__name__)

_INFC_RES_XMIT_LIMIT = 15
# INFCs that may wait for their answer at once, and notifications kept for
# somebody to read. A meter sends a few of either in an hour
_INFC_LIMIT = 32
_NOTIFICATION_LIMIT = 1000

# the least the meter has to be given before it may be asked again, from the
# application interface specification 1.10, table 2-5: more for several
# properties at once, and for a history whatever the number
_RESPONSE_TIMER_1 = 20
_RESPONSE_TIMER_2 = 60
_HISTORICAL_DATA = frozenset((EchonetPropertyCode.historical_cumulative_energy_1,
                              EchonetPropertyCode.historical_cumulative_energy_1_reversed,
                              EchonetPropertyCode.historical_cumulative_energy_2,
                              EchonetPropertyCode.historical_cumulative_energy_3))

# who an INFC may be addressed to here: the controller, every controller, and
# the node itself
_NODE_PROFILE_EOJ = b'\x0E\xF0\x01'
_REPLY_AS = {CONTROLLER_EOJ: CONTROLLER_EOJ,
             CONTROLLER_EOJ[:2] + b'\x00': CONTROLLER_EOJ,
             _NODE_PROFILE_EOJ: _NODE_PROFILE_EOJ,
             _NODE_PROFILE_EOJ[:2] + b'\x00': _NODE_PROFILE_EOJ}


def _require_seconds(name: str, value: int | float) -> None:
    if not math.isfinite(value):
        raise MomongaValueError('%s must be a finite number of seconds, not %s' % (name, value))


def _require_str(name: str, value: object) -> None:
    # not the value itself, which may be a credential
    if not isinstance(value, str):
        raise MomongaValueError('%s must be a string, not %s' % (name, type(value).__name__))


def _in_hex(epc: object) -> str:
    return '%02X' % epc if isinstance(epc, int) else repr(epc)


class _ReplayableIterator:
    def __init__(self, source: Iterable[float]) -> None:
        self._source = source
        self._seen: list[float] = []
        self._lock = threading.Lock()

    def __iter__(self) -> Iterator[float]:
        source = iter(self._source)
        for i in itertools.count():
            with self._lock:  # two requests may be recovering at once
                if i == len(self._seen):
                    try:
                        self._seen.append(next(source))
                    except StopIteration:
                        return
                delay = self._seen[i]
            yield delay


class _Life:
    """What a Momonga is between one close() and the next.

    Whatever opens the session, or waits for it, belongs to the life it began in
    and ends with that, however soon the next one starts. What is known of those
    at work is kept here for the same reason: what goes on in a life that is over
    says nothing about this one.
    """

    def __init__(self) -> None:
        # a plain flag, waited for with _changed: an Event is set under a lock that
        # a signal handler would wait for, in the very thread that holds it
        self.over = False
        self.rebuilders = 0     # threads rebuilding the session, or about to try again
        self.lost = False       # a rebuild failed, which is not the same as never open

    def is_over(self) -> bool:
        return self.over


class Momonga:
    """A session with a low-voltage smart electric energy meter over Route B.

    Opening scans for the meter's PAN and establishes a PANA session, which
    takes tens of seconds to a few minutes; use it as a context manager, or
    call open() and close() yourself.

        with Momonga(rbid, pwd, dev) as mo:
            print(mo.get_instantaneous_power())

    Readings come back as None where the meter reports no data, so check
    before doing arithmetic on one.

    Two failure groups are worth catching by their base.
    MomongaConnectionFailure is the radio or the device below the session -
    wait and try again. MomongaNeedToReopen is the session itself - build a
    new one, or set reopen_delays and let this class do it.

    What is in neither is not one kind of thing. MomongaRuntimeError and
    MomongaValueError are calls that cannot work. MomongaResponseNotPossible
    is the meter saying it cannot do what it was asked, most often for want of
    the property. MomongaResponseNotExpected is a
    reply that could not be read, and there the session is fine and the next
    request usually goes through.
    """
    def __init__(self,
                 rbid: str,
                 pwd: str,
                 dev: str,
                 baudrate: int = 115200,
                 reset_dev: bool = True,
                 reopen_delays: Iterable[float] | Callable[[], Iterable[float]] | None = None,
                 scan_retries: int = 3,
                 join_retries: int = 3,
                 sksendto_sec: int = DEFAULT_SKSENDTO_SEC,
                 ) -> None:
        for name, value in (('rbid', rbid), ('pwd', pwd), ('dev', dev)):
            _require_str(name, value)
        self.xmit_retries = 12
        self.recv_timeout = None
        self.xmit_timeout = 300
        self.internal_xmit_interval = 5
        self._transaction_id: int = 0
        self.energy_unit: int | float = 1
        self.energy_coefficient: int = 1
        self.lqi: int | None = None
        self.rssi: float | None = None
        self.is_open: bool = False
        # A one-shot iterator would be spent after the first outage, so it is
        # wrapped to replay. That only holds inside this instance: hand the
        # same iterator to a second Momonga and it carries on from where this
        # one left it. Pass a callable to say "a fresh schedule each time" and
        # have it hold everywhere.
        if (reopen_delays is not None and not callable(reopen_delays)
                and iter(reopen_delays) is reopen_delays):
            reopen_delays = _ReplayableIterator(reopen_delays)
        self.reopen_delays: Iterable[float] | Callable[[], Iterable[float]] | None = reopen_delays
        self._request_lock: threading.Lock = threading.Lock()
        # a history is two requests, one to say which and one to read it, and
        # nobody else's choice may come between them
        self._history_lock = threading.RLock()
        # one thread at a time opens or reopens. close() does not wait for it
        self._reopen_lock = threading.RLock()
        self._life = _Life()
        # held to change is_open, the life or what it says, and told of each
        self._changed = threading.Condition()
        self._local: threading.local = threading.local()

        self._infc_pending: collections.deque[
            tuple[bytes, float, MomongaSessionManager]] = collections.deque()
        self._infc_lock = threading.Lock()
        self._infc_answering = False
        self._dropping_notifications = False
        self._rbid: str = rbid
        self._pwd: str = pwd
        self._dev: str = dev
        self._baudrate: int = baudrate
        self._reset_dev: bool = reset_dev
        self._scan_retries = scan_retries
        self._join_retries = join_retries
        self._sksendto_sec = sksendto_sec
        self.session_manager = self._new_session_manager()

    def _new_session_manager(self) -> MomongaSessionManager:
        return MomongaSessionManager(self._rbid, self._pwd, self._dev, self._baudrate,
                                     self._reset_dev, self._scan_retries,
                                     self._join_retries, self._sksendto_sec)

    def _init_energy_unit(self) -> None:
        logger.debug('Initializing the energy unit and coefficient.')
        self.energy_unit = self.get_unit_for_cumulative_energy()
        self._pause(self.internal_xmit_interval)
        try:
            self.energy_coefficient = self.get_coefficient_for_cumulative_energy()
        except MomongaResponseNotPossible as e:  # due to the property 0xD3 is optional.
            # the meter says the same when it has one and cannot give it just
            # now, and every reading would be out by that factor from then on
            self._pause(self.internal_xmit_interval)
            if self._has_coefficient():
                raise MomongaNeedToReopen('The smart meter has a coefficient for its cumulative'
                                          ' energy but did not give it.') from e
            self.energy_coefficient = 1
        self._pause(self.internal_xmit_interval)

    def _has_coefficient(self) -> bool:
        try:
            return (EchonetPropertyCode.coefficient_for_cumulative_energy
                    in self.get_properties_to_get_values())
        except MomongaResponseNotPossible:
            return False

    @property
    def xmit_retries(self) -> int:
        """How many times one request may be sent, the first time included.

        Running out raises MomongaNeedToReopen.
        """
        return self._xmit_retries

    @xmit_retries.setter
    def xmit_retries(self, value: int) -> None:
        require_count('xmit_retries', value)
        self._xmit_retries = value

    @property
    def recv_timeout(self) -> int | float | None:
        """Seconds to wait for an answer before sending the request again.

        None waits as long as the specification asks a controller to: 20
        seconds, or 60 for more than one property or for a history. Multiplied
        by xmit_retries, this is roughly how long a silent meter is waited on,
        not counting time spent waiting to transmit, which xmit_timeout bounds.
        """
        return self._recv_timeout

    @recv_timeout.setter
    def recv_timeout(self, value: int | float | None) -> None:
        if value is not None:
            _require_seconds('recv_timeout', value)
            if value <= 0:
                raise MomongaValueError('recv_timeout must be more than 0, not %s' % value)
        self._recv_timeout = value

    def _response_timeout(self,
                          properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                          ) -> int | float:
        if self.recv_timeout is not None:
            return self.recv_timeout
        if len(properties) > 1 or any(p.epc in _HISTORICAL_DATA for p in properties):
            return _RESPONSE_TIMER_2
        return _RESPONSE_TIMER_1

    @property
    def xmit_timeout(self) -> int | float:
        """Seconds one request may spend waiting to transmit.

        The time the module takes to accept the packet counts too, so zero
        sends nothing and fails every request. The longest wait the gate itself will
        run is 3600. Exceeding it raises MomongaXmitTimeout, which
        reopen_delays covers. The allowance is for the whole request, not
        for each retry.
        """
        return self._xmit_timeout

    @xmit_timeout.setter
    def xmit_timeout(self, value: int | float) -> None:
        if value is None:  # pyright: ignore[reportUnnecessaryComparison]
            raise MomongaValueError('xmit_timeout must be a number of seconds.'
                                    ' Use %s for the longest wait the gate will run.'
                                    % GATE_WAIT_LIMIT)
        _require_seconds('xmit_timeout', value)
        if value < 0:
            raise MomongaValueError('xmit_timeout must not be negative, not %s' % value)
        self._xmit_timeout = value

    @property
    def internal_xmit_interval(self) -> int | float:
        """Seconds to leave between transmissions of its own.

        Used inside open(), and before sending again when the module reports that
        a transmission failed. Not used when a request is repeated because the
        meter did not answer.
        """
        return self._internal_xmit_interval

    @internal_xmit_interval.setter
    def internal_xmit_interval(self, value: int | float) -> None:
        _require_seconds('internal_xmit_interval', value)
        if value < 0:
            raise MomongaValueError('internal_xmit_interval must not be negative, not %s' % value)
        self._internal_xmit_interval = value

    def __enter__(self) -> Self:
        return self.open()

    def __exit__(self,
                 type: builtins.type[BaseException] | None,
                 value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if value is None:
            self.close()
            return

        try:
            self.close()
        except Exception:
            logger.warning('Failed to close the session while %s was propagating. '
                           'Keeping the original exception.',
                           value.__class__.__name__, exc_info=True)

    def _route_meter_frame(self, frame: SkParsedRxUdp) -> None:
        self.lqi = frame.lqi
        self.rssi = frame.rssi
        if frame.data[ECHONET_EHD_SLICE] != ECHONET_LITE_EHD:
            return
        seoj = frame.data[ECHONET_SEOJ_SLICE] if len(frame.data) >= 7 else b''
        esv = frame.data[ECHONET_ESV_OFFSET] if len(frame.data) > 10 else -1
        if esv == EchonetServiceCode.infc and seoj in (SMART_METER_EOJ, _NODE_PROFILE_EOJ):
            self._answer_infc(frame.data)
        if seoj != SMART_METER_EOJ:
            return
        if esv in (EchonetServiceCode.inf, EchonetServiceCode.infc):
            self._keep_notification(frame)
        else:
            self.session_manager.recv_q.put(frame)

    def _keep_notification(self, frame: SkParsedRxUdp) -> None:
        notif_q = self.session_manager.notif_q
        if notif_q.qsize() < _NOTIFICATION_LIMIT:
            self._dropping_notifications = False
        else:
            try:
                notif_q.get_nowait()
            except queue.Empty:
                pass
            # once will do: a program that only asks for readings never reads them
            if not self._dropping_notifications:
                logger.warning('Keeping only the latest %d notifications from now on.'
                               ' Nobody is reading them.', _NOTIFICATION_LIMIT)
            self._dropping_notifications = True
        notif_q.put(frame)

    def _answer_infc(self, data: bytes) -> None:
        """Have an INFC answered by a thread that does nothing else.

        Not by this one: the module's answer to the reply comes after events only
        the receiver can deal with. One thread sends them all, so that a request
        never has more than one reply ahead of it.
        """
        with self._infc_lock:
            if len(self._infc_pending) >= _INFC_LIMIT:
                self._infc_pending.popleft()
                logger.warning('Too many INFCs are waiting for an answer. Leaving the oldest without one.')
            self._infc_pending.append((data, time.monotonic() + _INFC_RES_XMIT_LIMIT,
                                       self.session_manager))
            if self._infc_answering:
                return
            threading.Thread(target=self._answer_pending_infcs,
                             name='momonga-infc-res', daemon=True).start()
            self._infc_answering = True

    def _answer_pending_infcs(self) -> None:
        while True:
            with self._infc_lock:
                if not self._infc_pending:
                    self._infc_answering = False
                    return
                data, deadline, session_manager = self._infc_pending.popleft()
            self._send_infc_res(data, session_manager, max(0.0, deadline - time.monotonic()))

    def open(self) -> Self:
        """Scan for the PAN and establish the PANA session.

        How long this takes is dominated by the radio: tens of seconds to a few
        minutes. A failure costs about the same before it raises, and raising is
        what it does - MomongaSkScanFailure if no PAN answered, MomongaSkJoinFailure
        if one did but the session never came up, MomongaNeedToReopen if it did and
        then the meter did not answer. scan_retries and join_retries raise both the
        time and the number of chances.
        """
        with self._until_closed(), self._my_turn() as wanted:
            if wanted:
                self._open_locked()
        return self

    @contextlib.contextmanager
    def _my_turn(self) -> Generator[bool, None, None]:
        """One at a time. False if the one before did what was wanted."""
        had_to_wait = not self._reopen_lock.acquire(blocking=False)
        if had_to_wait:
            self._reopen_lock.acquire()
        try:
            wanted = not (had_to_wait and self.is_open)
            if wanted:
                self._raise_if_closed()
            yield wanted
        finally:
            self._reopen_lock.release()

    def _open_locked(self) -> None:
        life: _Life = self._local.life
        if not self._is_rebuilding():
            life.lost = False
        logger.info('Opening Momonga.')
        if self.is_open:
            logger.debug('There is a session already. It makes way for the new one.')
            self._end_session()
            # a request that waits to replace the old one must be able to tell
            self.session_manager = self._new_session_manager()
        self.lqi = None
        self.rssi = None
        session_manager = self.session_manager
        session_manager.on_meter_frame = self._route_meter_frame
        session_manager.should_stop = life.is_over
        session_manager.open()
        try:
            self._pause(self.internal_xmit_interval)
            self._local.opening = True
            try:
                self._init_energy_unit()
            finally:
                self._local.opening = False
            # only now: a reading taken before the unit is known would be wrong
            with self._changed:
                self._raise_if_closed()
                self.is_open = True
                # once more, as the lock does not keep out a signal handler. Nobody
                # else is to see the session open if it is not
                if life.over:
                    self.is_open = False
                    self._raise_if_closed()
                life.lost = False
                self._changed.notify_all()
        except BaseException as err:  # an interrupt must not leave the session up either
            self.is_open = False
            try:
                session_manager.close()
            except Exception as e:
                logger.warning('Failed to close the session that could not be opened. %s: %s',
                               type(e).__name__, e)
            if life.over and isinstance(err, MomongaNeedToReopen):
                self._raise_if_closed(err)  # whatever it was that close() cut short
            raise
        logger.info('Momonga is open.')

    def close(self) -> None:
        """End the PANA session and let the device go.

        Safe to call on a session that is already closed. A request still
        waiting to rebuild the session gives up rather than bring it back.
        """
        self._finish_closing(self._begin_closing())

    def _begin_closing(self) -> Callable[[], None]:
        """End everything that is going on, at once. What is left takes time."""
        with self._changed:
            # all at once: a request that began in the new life and still found
            # the session open would bring it back
            life, self._life = self._life, _Life()
            life.over = True
            self.is_open = False
            self._changed.notify_all()
            return self.session_manager.close_later()

    def _end_session(self) -> None:
        self.is_open = False
        self._finish_closing(self.session_manager.close)

    def _finish_closing(self, close: Callable[[], None]) -> None:
        logger.info('Closing Momonga.')
        close()
        logger.info('Momonga is closed.')

    def reopen(self) -> None:
        """End the session and build a new one in its place.

        For recovering by hand after MomongaNeedToReopen. With reopen_delays set
        this happens on its own and there is no reason to call it.

        is_open is False while it runs. A request from another thread during that
        window raises MomongaNeedToReopen, or goes through the schedule of its
        own if reopen_delays is set. get_notification() waits for the new session
        rather than failing. A second call from another thread waits for the
        first and is content with the session that one built, if it built one.
        """
        with self._until_closed(), self._my_turn() as wanted:
            if wanted:
                with self._rebuilding():
                    self._reopen_locked()

    def _reopen_locked(self) -> None:
        logger.info('Reopening Momonga session.')
        self._local.reopening = True
        try:
            try:
                self._end_session()
            except Exception:
                logger.debug('Error closing Momonga during reopen (ignored)', exc_info=True)

            self.session_manager = self._new_session_manager()
            self.open()
        except BaseException:
            self._local.life.lost = True
            raise
        finally:
            self._local.reopening = False
        logger.info('Momonga session reopened successfully.')

    @contextlib.contextmanager
    def _rebuilding(self) -> Generator[None, None, None]:
        life: _Life = self._local.life
        with self._changed:
            life.rebuilders += 1
        try:
            yield
        finally:
            with self._changed:
                life.rebuilders -= 1
                self._changed.notify_all()

    @contextlib.contextmanager
    def _until_closed(self) -> Generator[None, None, None]:
        """Do something for the session as it is now, and not for a later one.

        From here on this thread answers to the close() that comes next, however
        many times Momonga is opened again after that.
        """
        outer = getattr(self._local, 'life', None)
        if outer is None:
            with self._changed:     # a close() that has begun goes first
                self._local.life = self._life
        try:
            yield
        finally:
            self._local.life = outer

    def _closed_during(self, delay: float) -> bool:
        """Wait out a delay, or less if the caller closes Momonga meanwhile."""
        life: _Life = self._local.life
        give_up_at = time.monotonic() + delay
        # in slices, as Ctrl-C does not get through to a longer wait on Windows
        while (left := give_up_at - time.monotonic()) > 1:
            if self._over_within(min(left, 1), life):
                return True
        return self._over_within(max(0.0, left), life)

    def _over_within(self, seconds: float, life: _Life) -> bool:
        with self._changed:
            return self._changed.wait_for(life.is_over, timeout=seconds)

    def _pause(self, seconds: int | float) -> None:
        if self._closed_during(seconds):
            self._raise_if_closed()

    def _is_rebuilding(self) -> bool:
        return getattr(self._local, 'reopening', False)

    def _is_opening(self) -> bool:
        return getattr(self._local, 'opening', False)

    def _raise_if_closed(self, cause: Exception | None = None) -> None:
        if self._local.life.over:
            raise MomongaSkCommandCancelled('Momonga was closed while the session'
                                            ' was being opened.') from cause

    @staticmethod
    def _property_block_is_complete(data: bytes, opc: int) -> bool:
        cur = 12
        for _ in range(opc):
            if cur + 2 > len(data):
                return False
            cur += 2 + data[cur + 1]
            if cur > len(data):
                return False
        return cur == len(data)  # a frame with more in it than it counts is to be discarded

    @staticmethod
    def _remaining(deadline: int | float | None) -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    def _reopen_in_progress(self) -> bool:
        return self._life.rebuilders > 0 and not self._is_rebuilding()

    def _raise_if_not_open(self) -> None:
        if self.is_open:  # a rebuild was finished since the caller looked
            return
        if self._life.lost:
            raise MomongaNeedToReopen('The Momonga session was lost and could not be rebuilt.'
                                      ' Close Momonga and open it again.')
        raise MomongaRuntimeError('Momonga is not open.')

    class Notification(TypedDict):
        """What the meter announced, and what it announced about.

        properties maps each property code the frame carried to the value its
        own getter would give, or to None where the frame carried no data. A
        value the parser could not read is left as the raw bytes.
        """
        esv: EchonetServiceCode
        properties: dict[EchonetPropertyCode | int, Any]

    def get_notification(self, timeout: int | float | None = None) -> Notification | None:
        """Take one notification the meter sent of its own accord.

        Waits up to timeout seconds, or until one arrives when timeout is None,
        and returns None if the wait runs out. None also comes back when the
        session ends under the wait or the frame could not be made out, so with
        no timeout it does not mean that nothing will follow.

        An INFC is answered for you when it arrives, whether or not anybody is
        reading. The reply is given 15 seconds to go out, and a warning is logged
        if it does not.
        """
        deadline = None if timeout is None else time.monotonic() + timeout

        if not self.is_open:
            with self._changed:
                if not self._changed.wait_for(lambda: self.is_open or not self._life.rebuilders,
                                              timeout=self._remaining(deadline)):
                    return None
            self._raise_if_not_open()

        session_manager = self.session_manager
        session_manager.raise_if_receiver_died()

        notif_q = session_manager.notif_q
        try:
            frame = notif_q.get(timeout=self._remaining(deadline))
        except queue.Empty:
            return None

        if frame is SESSION_ENDED:
            notif_q.put(SESSION_ENDED)  # for whoever else is waiting on this session
            return None

        data = frame.data
        if len(data) < 12:
            logger.warning('Received a malformed notification frame (too short: %d bytes). Discarding.', len(data))
            return None
        esv = data[ECHONET_ESV_OFFSET]
        opc = data[ECHONET_OPC_OFFSET]

        if not self._property_block_is_complete(data, opc):
            logger.warning('Received a notification frame of the wrong length (%d bytes for OPC %d). Discarding.', len(data), opc)
            return None

        properties: dict[EchonetPropertyCode | int, Any] = {}
        cur = 12
        for _ in range(opc):
            try:
                epc = EchonetPropertyCode(data[cur])
            except ValueError:
                epc = data[cur]
            cur += 1
            pdc = data[cur]
            cur += 1
            edt = data[cur:cur + pdc] if pdc > 0 else None
            cur += pdc

            if edt is not None:
                properties[epc] = self._parse_or_keep_raw(epc, edt)
            else:
                properties[epc] = None

        return {'esv': EchonetServiceCode(esv), 'properties': properties}

    @staticmethod
    def _parse_or_wrap(epc: EchonetPropertyCode | int,
                       edt: bytes | None,
                       parser: Callable[..., _Parsed],
                       *args: Any) -> _Parsed:
        """Read one property, or say that the response could not be read.

        A parser hands an EDT that got past its length check to datetime, int
        and bytes.decode, and those raise ValueError or UnicodeDecodeError for
        a value out of range - a month of 13, a year of 0, a serial number
        that is not UTF-8. Those are the meter being unreadable, which is what
        MomongaResponseNotExpected means, and a caller told to catch
        MomongaError has no reason to expect anything else.
        """
        try:
            return parser(edt, *args)
        except MomongaError:
            raise
        except Exception as e:
            raise MomongaResponseNotExpected(
                'Could not read EPC %02X out of the response (%s bytes). %s: %s'
                % (epc, 'no' if edt is None else len(edt), type(e).__name__, e)) from e

    def _parse_or_keep_raw(self, epc: EchonetPropertyCode | int, edt: bytes) -> Any:
        parser = PARSER_MAP.get(epc)
        if parser is None:
            return edt
        try:
            if parser in ENERGY_PARSERS:
                return parser(edt, self.energy_unit, self.energy_coefficient)
            return parser(edt)
        except Exception as e:
            logger.warning('Could not read EPC %02X out of a notification (%d bytes). '
                           'Keeping the raw value. %s: %s', epc, len(edt), type(e).__name__, e)
            return edt

    def _send_infc_res(self,
                       infc_data: bytes,
                       session_manager: MomongaSessionManager,
                       timeout: int | float = _INFC_RES_XMIT_LIMIT,
                       ) -> None:
        reply_as = _REPLY_AS.get(infc_data[ECHONET_DEOJ_SLICE])
        if (reply_as is None or len(infc_data) < 12
                or not self._property_block_is_complete(infc_data, infc_data[ECHONET_OPC_OFFSET])):
            logger.warning('Received an INFC that cannot be answered (%d bytes).', len(infc_data))
            return
        header = (ECHONET_LITE_EHD
                  + infc_data[ECHONET_TID_SLICE]
                  + reply_as
                  + infc_data[ECHONET_SEOJ_SLICE]
                  + EchonetServiceCode.infc_res.to_bytes(1, 'big'))
        opc = infc_data[ECHONET_OPC_OFFSET]
        props = b''
        cur = 12
        for _ in range(opc):
            props += infc_data[cur:cur + 1]  # EPC
            cur += 1
            pdc = infc_data[cur]
            cur += 1 + pdc
            props += b'\x00'               # PDC = 0, no EDT in response
        payload = header + opc.to_bytes(1, 'big') + props
        try:
            session_manager.xmitter(payload, timeout=timeout)
        except Exception:
            logger.warning('Failed to send INFC_Res.', exc_info=True)

    def _get_transaction_id(self) -> int:
        self._transaction_id = (self._transaction_id + 1) & 0xFFFF
        return self._transaction_id

    @staticmethod
    def _build_request_header(tid: int, esv: EchonetServiceCode) -> bytes:
        return (ECHONET_LITE_EHD
                + tid.to_bytes(4, 'big')[-2:]
                + CONTROLLER_EOJ
                + SMART_METER_EOJ
                + esv.to_bytes(1, 'big'))

    @staticmethod
    def _tid_bytes(tid: int) -> bytes:
        return tid.to_bytes(4, 'big')[-2:]

    def _build_payload(self,
                       tid: int,
                       esv: EchonetServiceCode,
                       properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                       ) -> bytes:
        if esv == EchonetServiceCode.set_c:
            with_data = [p for p in properties if isinstance(p, EchonetPropertyWithData)]
            return self._build_request_payload_with_data(tid, esv, with_data)
        if esv == EchonetServiceCode.get:
            plain = [EchonetProperty(p.epc) for p in properties]
            return self._build_request_payload(tid, esv, plain)
        raise MomongaRuntimeError('Unsupported service code.')

    def _build_request_payload_with_data(self,
                                         tid: int,
                                         esv: EchonetServiceCode,
                                         properties_with_data: list[EchonetPropertyWithData],
                                         ) -> bytes:
        header = self._build_request_header(tid, esv)
        opc = len(properties_with_data).to_bytes(1, 'big')
        payload = header + opc
        for pd in properties_with_data:
            edt = pd.edt if pd.edt is not None else b''
            payload += (pd.epc.to_bytes(1, 'big')
                        + len(edt).to_bytes(1, 'big')
                        + edt)

        return payload

    def _build_request_payload(self,
                               tid: int,
                               esv: EchonetServiceCode,
                               properties: list[EchonetProperty],
                               ) -> bytes:
        header = self._build_request_header(tid, esv)
        opc = len(properties).to_bytes(1, 'big')
        payload = header + opc
        for p in properties:
            epc = p.epc.to_bytes(1, 'big')
            pdc = b'\x00'
            payload += epc + pdc

        return payload

    @staticmethod
    def _extract_response_payload(data: bytes,
                                  tid: int,
                                  req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                                  ) -> list[EchonetPropertyWithData]:
        if len(data) < 12:
            raise MomongaResponseNotExpected('The response is too short: %d bytes.' % len(data))

        ehd = data[ECHONET_EHD_SLICE]
        if ehd != ECHONET_LITE_EHD:
            raise MomongaResponseNotExpected('The data format is not ECHONET Lite EDATA format 1.')

        if data[ECHONET_TID_SLICE] != tid.to_bytes(4, 'big')[-2:]:
            raise MomongaResponseNotExpected('The transaction ID does not match.')

        seoj = data[ECHONET_SEOJ_SLICE]
        if seoj != SMART_METER_EOJ:
            raise MomongaResponseNotExpected('The source is not a smart meter.')

        deoj = data[ECHONET_DEOJ_SLICE]
        if deoj != CONTROLLER_EOJ:
            raise MomongaResponseNotExpected('The destination is not a controller.')

        esv = data[ECHONET_ESV_OFFSET]
        if 0x50 <= esv <= 0x5F:
            raise MomongaResponseNotPossible('The smart meter answered that it could not do this. ESV: %X' % esv)

        opc = data[ECHONET_OPC_OFFSET]
        req_opc = len(req_properties)
        if opc != req_opc:
            raise MomongaResponseNotExpected(
                'Unexpected packet format. OPC was expected to be %s but %d was set.' % (req_opc, opc))

        if not Momonga._property_block_is_complete(data, opc):
            raise MomongaResponseNotExpected('The response has the wrong length: %d bytes for OPC %d.' % (len(data), opc))

        properties: list[EchonetPropertyWithData] = []
        cur = 12
        for rp in req_properties:
            raw = data[cur]
            try:
                epc: EchonetPropertyCode | int = EchonetPropertyCode(raw)
            except ValueError:
                epc = raw

            if epc != rp.epc:
                raise MomongaResponseNotExpected('The property code does not match. EPC: %X' % rp.epc)

            cur += 1
            pdc = data[cur]
            cur += 1
            if pdc == 0:
                edt = None
            else:
                edt_from = cur
                cur += pdc
                edt = data[edt_from:cur]

            properties.append(EchonetPropertyWithData(epc, edt))

        return properties

    def _request(self,
                 esv: EchonetServiceCode,
                 req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                 ) -> list[EchonetPropertyWithData]:
        logger.debug('Checking if Momonga is open: is_open=%s', self.is_open)
        if not self.is_open and not self._is_opening():
            if self._reopen_in_progress():
                raise MomongaNeedToReopen('A reopen of the Momonga session is in progress.')
            self._raise_if_not_open()

        with self._request_lock:
            return self._request_locked(esv, req_properties)

    def _request_locked(self,
                        esv: EchonetServiceCode,
                        req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                        ) -> list[EchonetPropertyWithData]:
        # one session from start to end: an attempt must not carry on in the next
        # session with what the last one was asked
        session_manager = self.session_manager
        # an answer to an earlier attempt answers this request just as well
        tids: dict[bytes, int] = {}
        tid = 0
        response_timeout = self._response_timeout(req_properties)

        while not session_manager.recv_q.empty():
            session_manager.recv_q.get()  # drops stored data

        ignored: MomongaResponseNotExpected | None = None
        xmit_budget = self.xmit_timeout
        for _ in range(self.xmit_retries):
            # the meter may have had the last one, even if the module says it
            # did not go out - an acknowledgement can be what was lost - and the
            # specification does not let it be sent again under the same id
            tid = self._get_transaction_id()
            tids[self._tid_bytes(tid)] = tid
            tx_payload = self._build_payload(tid, esv, req_properties)
            xmit_started = time.monotonic()
            try:
                session_manager.xmitter(tx_payload, timeout=xmit_budget)
            finally:
                xmit_budget = max(0.0, xmit_budget - (time.monotonic() - xmit_started))
            response_deadline = time.monotonic() + response_timeout
            while True:
                try:
                    res = session_manager.recv_q.get(timeout=self._remaining(response_deadline))
                except queue.Empty:
                    logger.warning('The request for transaction id "%04X" timed out.', tid)
                    break  # to rexmit the request.

                if res is SESSION_ENDED:
                    session_manager.raise_if_receiver_died()
                    raise MomongaNeedToReopen('The session ended before the smart meter answered.'
                                              ' Close Momonga and open it again.')

                if isinstance(res, SkParsedEvent):
                    if res.num == SkEventNum.tx_done:
                        param = res.param
                        if param == SkTxResult.success:
                            logger.info('Successfully transmitted a request packet for transaction id "%04X".', tid)
                            continue
                        elif param == SkTxResult.failure:
                            logger.info('Retransmitting the request packet for transaction id "%04X".', tid)
                            time.sleep(self.internal_xmit_interval)
                            break  # to rexmit the request.
                        elif param == SkTxResult.neighbor_solicitation:
                            logger.info('Transmitting neighbor solicitation packets.')
                            continue
                        else:
                            logger.debug('A message for event 21 with an unknown parameter "%s" will be ignored.', param)
                            continue
                    elif res.num == SkEventNum.neighbor_discovery:
                        logger.info('Received a neighbor advertisement packet.')
                        continue
                    else:
                        continue
                elif isinstance(res, SkParsedRxUdp):
                    answered = tids.get(res.data[ECHONET_TID_SLICE], tid)
                    try:
                        self._raise_if_from_elsewhere(res, session_manager.smart_meter_addr)
                        res_properties = self._extract_response_payload(res.data, answered, req_properties)
                    except MomongaResponseNotExpected as e:
                        logger.warning('Ignoring a packet that does not answer the request. %s', e)
                        ignored = e
                        continue

                    logger.info('Successfully received a response packet for transaction id "%04X".', answered)
                    return res_properties
                else:
                    continue
        logger.error('Gave up obtaining a response for transaction id "%04X". Close Momonga and open it again.', tid)
        raise MomongaNeedToReopen('Gave up obtaining a response for transaction id "%04X".'
                                  ' Close Momonga and open it again.%s'
                                  % (tid, '' if ignored is None else
                                     ' The last packet that came was ignored: %s' % ignored)) from ignored

    @staticmethod
    def _raise_if_from_elsewhere(res: SkParsedRxUdp, smart_meter_addr: str | None) -> None:
        if res.dst_port != ECHONET_LITE_PORT:  # the source port is not specified
            raise MomongaResponseNotExpected('It was sent to port %d.' % res.dst_port)
        if res.side:
            raise MomongaResponseNotExpected('It came in on the HAN side.')
        if res.src_addr != smart_meter_addr:
            raise MomongaResponseNotExpected('It did not come from the smart meter.')

    def _session_in_use(self) -> MomongaSessionManager | None:
        """The session a request is about to go through, if there is one.

        While another thread rebuilds it there is not, and a request refused for
        that says nothing against the session that comes out.
        """
        return self.session_manager if self.is_open else None

    def _reopen_once(self, failed_session_manager: MomongaSessionManager | None) -> None:
        with self._reopen_lock:
            if self.is_open and self.session_manager is not failed_session_manager:
                return
            self.reopen()

    @staticmethod
    def _as_reopen_error(err: Exception) -> MomongaNeedToReopen:
        if isinstance(err, MomongaNeedToReopen):
            return err
        wrapped = MomongaNeedToReopen('%s: %s' % (type(err).__name__, err))
        wrapped.__cause__ = err
        return wrapped

    def _request_with_recovery(self,
                               esv: EchonetServiceCode,
                               req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                               ) -> list[EchonetPropertyWithData]:
        if (self.reopen_delays is None or self._is_rebuilding()
                or self._is_opening()):
            return self._request(esv, req_properties)

        with self._until_closed():
            return self._request_or_recover(esv, req_properties, self.reopen_delays)

    def _request_or_recover(self,
                            esv: EchonetServiceCode,
                            req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                            reopen_delays: Iterable[float] | Callable[[], Iterable[float]],
                            ) -> list[EchonetPropertyWithData]:
        failed_session_manager = self._session_in_use()
        try:
            return self._request(esv, req_properties)
        except (MomongaNeedToReopen, OSError) as initial_err:
            last_error: MomongaNeedToReopen = self._as_reopen_error(initial_err)
            logger.warning('Session needs reopen, attempting recovery.')

        with self._rebuilding():
            return self._recover(esv, req_properties, reopen_delays,
                                 failed_session_manager, last_error)

    def _recover(self,
                 esv: EchonetServiceCode,
                 req_properties: list[EchonetPropertyWithData] | list[EchonetProperty],
                 reopen_delays: Iterable[float] | Callable[[], Iterable[float]],
                 failed_session_manager: MomongaSessionManager | None,
                 last_error: MomongaNeedToReopen,
                 ) -> list[EchonetPropertyWithData]:
        schedule = reopen_delays() if callable(reopen_delays) else reopen_delays
        for delay in schedule:
            delay = float(delay)
            if delay < 0:
                raise MomongaValueError('reopen_delays must not contain negative values.')

            if self._closed_during(delay):
                logger.info('Momonga was closed. Giving up the recovery.')
                raise last_error
            try:
                self._reopen_once(failed_session_manager)
            except (MomongaError, OSError) as err:
                logger.warning('Reopen attempt failed after waiting %s seconds: %s: %s',
                               delay, type(err).__name__, err)
                last_error = self._as_reopen_error(err)
                failed_session_manager = self._session_in_use()
                continue

            failed_session_manager = self._session_in_use()
            try:
                return self._request(esv, req_properties)
            except (MomongaNeedToReopen, OSError) as err:
                logger.warning('The request failed again after reopening: %s: %s',
                               type(err).__name__, err)
                last_error = self._as_reopen_error(err)

        logger.error('All reopen attempts exhausted.')
        raise last_error

    def _request_to_set(self,
                        properties_with_data: list[EchonetPropertyWithData]
                        ) -> None:
        self._request_with_recovery(EchonetServiceCode.set_c, properties_with_data)

    def _request_to_get(self,
                        properties: list[EchonetProperty],
                        ) -> list[EchonetPropertyWithData]:
        return self._request_with_recovery(EchonetServiceCode.get, properties)

    @staticmethod
    def _check_history(epc: EchonetPropertyCode | int, edt: bytes | None, asked: bytes) -> None:
        """Refuse a history of some other day or time than the one asked for.

        The specification tells a controller to compare the two. Another
        controller may have chosen in between, and a session rebuilt between the
        two requests is known to undo the choice on some meters.
        """
        if edt is not None and len(edt) >= len(asked) and edt[:len(asked)] != asked:
            raise MomongaResponseNotExpected(
                'The history in EPC %02X is not the one that was asked for: %s, not %s.'
                % (epc, edt[:len(asked)].hex(), asked.hex()))

    def get_operation_status(self) -> bool | None:
        """Whether the meter says it is operating.

        None when it will not say.
        """
        req = EchonetProperty(EchonetPropertyCode.operation_status)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_operation_status)

    def get_installation_location(self) -> str:
        """Where the meter says it is installed."""
        req = EchonetProperty(EchonetPropertyCode.installation_location)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_installation_location)

    def get_standard_version(self) -> str:
        """The release of the ECHONET Lite property set the meter implements."""
        req = EchonetProperty(EchonetPropertyCode.standard_version_information)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_standard_version_information)

    def get_fault_status(self) -> bool | None:
        """Whether the meter is reporting a fault.

        True means a fault is present. None when it will not say.
        """
        req = EchonetProperty(EchonetPropertyCode.fault_status)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_fault_status)

    def get_manufacturer_code(self) -> bytes:
        """The three-byte manufacturer code."""
        req = EchonetProperty(EchonetPropertyCode.manufacturer_code)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_manufacturer_code)

    def get_serial_number(self) -> str:
        """The meter's serial number.

        Twelve characters. A shorter number comes with the spaces or NULs the
        meter fills the rest with.
        """
        req = EchonetProperty(EchonetPropertyCode.serial_number)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_serial_number)

    def get_current_time_setting(self) -> datetime.time:
        """The time the meter is keeping."""
        req = EchonetProperty(EchonetPropertyCode.current_time_setting)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_current_time_setting)

    def get_current_date_setting(self) -> datetime.date:
        """The date the meter is keeping."""
        req = EchonetProperty(EchonetPropertyCode.current_date_setting)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_current_date_setting)

    def get_properties_for_status_notification(self) -> set[EchonetPropertyCode | int]:
        """The properties the meter announces when they change.

        Take the announcements with get_notification().
        """
        req = EchonetProperty(EchonetPropertyCode.properties_for_status_notification)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_property_map)

    def get_properties_to_set_values(self) -> set[EchonetPropertyCode | int]:
        """The properties the meter will let you write."""
        req = EchonetProperty(EchonetPropertyCode.properties_to_set_values)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_property_map)

    def get_properties_to_get_values(self) -> set[EchonetPropertyCode | int]:
        """The properties the meter will let you read."""
        req = EchonetProperty(EchonetPropertyCode.properties_to_get_values)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_property_map)

    def get_route_b_id(self) -> dict[str, bytes]:
        """The Route-B identifier, split into its two parts.

        {'manufacturer code': bytes, 'authentication id': bytes}
        """
        req = EchonetProperty(EchonetPropertyCode.route_b_id)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_route_b_id)

    def get_one_minute_measured_cumulative_energy(self) -> dict[str, datetime.datetime |
                                                                     dict[str, int | float | None]]:
        """Cumulative energy in both directions, as of the last minute boundary.

        {'timestamp': datetime, 'cumulative energy': {'normal direction': kWh,
        'reverse direction': kWh}}. Either direction is None when the meter has no
        value for it.
        """
        req = EchonetProperty(EchonetPropertyCode.one_minute_measured_cumulative_energy)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_one_minute_measured_cumulative_energy,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def get_coefficient_for_cumulative_energy(self) -> int:
        """The coefficient the meter's raw energy counts carry.

        Already applied to the cumulative energy readings, which are the only
        ones it bears on.
        """
        req = EchonetProperty(EchonetPropertyCode.coefficient_for_cumulative_energy)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_coefficient_for_cumulative_energy)

    def get_number_of_effective_digits_for_cumulative_energy(self) -> int:
        """How many digits of the cumulative energy counter are significant."""
        req = EchonetProperty(EchonetPropertyCode.number_of_effective_digits_for_cumulative_energy)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_number_of_effective_digits_for_cumulative_energy)

    def get_measured_cumulative_energy(self,
                                       reverse: bool = False,
                                       ) -> int | float | None:
        """Cumulative energy, in kWh.

        Pass reverse=True for energy flowing the other way. None when the meter has
        no value.
        """
        if not reverse:
            epc = EchonetPropertyCode.measured_cumulative_energy
        else:
            epc = EchonetPropertyCode.measured_cumulative_energy_reversed

        req = EchonetProperty(epc)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_measured_cumulative_energy,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def get_unit_for_cumulative_energy(self) -> int | float:
        """The unit the meter counts energy in, as a multiple of one kWh.

        Already applied to the cumulative energy readings. Instantaneous power
        and current are not counted in it and are returned as they come.
        """
        req = EchonetProperty(EchonetPropertyCode.unit_for_cumulative_energy)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_unit_for_cumulative_energy)

    def get_historical_cumulative_energy_1(self,
                                           day: int = 0,
                                           reverse: bool = False,
                                           ) -> list[dict[str, datetime.datetime | int | float | None]]:
        """A day of cumulative energy, half-hourly, in kWh.

        day is how many days back to read: 0 is today, 1 yesterday. Pass
        reverse=True for energy flowing the other way. Each entry is
        {'timestamp': datetime, 'cumulative energy': kWh}, where the energy is None
        if the meter has no value for it.

        The timestamps are this library's, not the meter's, so a read that spans
        midnight can date its entries a day off.
        """
        if not reverse:
            epc = EchonetPropertyCode.historical_cumulative_energy_1
        else:
            epc = EchonetPropertyCode.historical_cumulative_energy_1_reversed

        req = EchonetProperty(epc)
        with self._history_lock:
            self.set_day_for_historical_data_1(day)
            res = self._request_to_get([req])[0]
        self._check_history(req.epc, res.edt, day.to_bytes(2, 'big'))
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_historical_cumulative_energy_1,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def set_day_for_historical_data_1(self,
                                      day: int = 0,
                                      ) -> None:
        """Choose which day request_to_get() reads history 1 for.

        0 is today, 1 yesterday. get_historical_cumulative_energy_1() sets the day
        it is given and overwrites this one.
        """
        edt = EchonetDataBuilder.build_edata_to_set_day_for_historical_data_1(day)
        req = EchonetPropertyWithData(EchonetPropertyCode.day_for_historical_data_1, edt)
        with self._history_lock:
            self._request_to_set([req])

    def get_day_for_historical_data_1(self) -> int | None:
        """Which day the meter gives history 1 for.

        None until a day has been set.
        """
        req = EchonetProperty(EchonetPropertyCode.day_for_historical_data_1)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_day_for_historical_data_1)

    def get_instantaneous_power(self) -> int | None:
        """Power right now, in watts.

        None when the meter has no value, or says it is out of range.
        """
        req = EchonetProperty(EchonetPropertyCode.instantaneous_power)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_instantaneous_power)

    def get_instantaneous_current(self) -> dict[str, float | None]:
        """Current right now, in amperes, per phase.

        {'r phase current': A, 't phase current': A}. Each phase is decided on its
        own, so one can be None while the other is a reading. None means what it
        does for get_instantaneous_power().
        """
        req = EchonetProperty(EchonetPropertyCode.instantaneous_current)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_instantaneous_current)

    def get_cumulative_energy_measured_at_fixed_time(self,
                                                     reverse: bool = False,
                                                     ) -> dict[str, datetime.datetime | int | float | None]:
        """Cumulative energy at the last half-hour boundary, in kWh.

        Pass reverse=True for energy flowing the other way. Returns
        {'timestamp': datetime, 'cumulative energy': kWh}, and the energy is None
        when the meter has no value.
        """
        if not reverse:
            epc = EchonetPropertyCode.cumulative_energy_measured_at_fixed_time
        else:
            epc = EchonetPropertyCode.cumulative_energy_measured_at_fixed_time_reversed

        req = EchonetProperty(epc)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_cumulative_energy_measured_at_fixed_time,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def get_historical_cumulative_energy_2(self,
                                           timestamp: datetime.datetime | None = None,
                                           num_of_data_points: int = 12,
                                           ) -> list[dict[str, datetime.datetime | None |
                                                               dict[str, int | float | None]]]:
        """Half-hourly cumulative energy in both directions, up to six hours.

        Reads back from timestamp, or from now when it is None. A time without a
        time zone is taken for Japan's, which is what the meter keeps.
        num_of_data_points is how many half-hourly data points to ask for,
        1 to 12. Each entry is {'timestamp': datetime, 'cumulative energy':
        {'normal direction': kWh, 'reverse direction': kWh}}, and either
        direction is None when the meter has no value for it.
        """
        if timestamp is None:
            timestamp = now_in_japan()

        req = EchonetProperty(EchonetPropertyCode.historical_cumulative_energy_2)
        with self._history_lock:
            self.set_time_for_historical_data_2(timestamp, num_of_data_points)
            res = self._request_to_get([req])[0]
        self._check_history(req.epc, res.edt, EchonetDataBuilder.build_edata_to_set_time_for_historical_data_2(
            timestamp, num_of_data_points)[:6])
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_historical_cumulative_energy_2,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def set_time_for_historical_data_2(self,
                                       timestamp: datetime.datetime,
                                       num_of_data_points: int = 12,
                                       ) -> None:
        """Choose which time request_to_get() reads history 2 from.

        A time without a time zone is taken for Japan's. num_of_data_points is
        how many half-hourly data points, 1 to 12.
        get_historical_cumulative_energy_2() sets what it is given and overwrites
        this.
        """
        edt = EchonetDataBuilder.build_edata_to_set_time_for_historical_data_2(timestamp,
                                                                               num_of_data_points)
        req = EchonetPropertyWithData(EchonetPropertyCode.time_for_historical_data_2, edt)
        with self._history_lock:
            self._request_to_set([req])

    def get_time_for_historical_data_2(self) -> dict[str, datetime.datetime | None | int]:
        """Which time the meter gives history 2 from, and how many points.

        {'timestamp': datetime | None, 'number of data points': int}
        """
        req = EchonetProperty(EchonetPropertyCode.time_for_historical_data_2)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_time_for_historical_data_2)

    def get_historical_cumulative_energy_3(self,
                                           timestamp: datetime.datetime | None = None,
                                           num_of_data_points: int = 10,
                                           ) -> list[dict[str, datetime.datetime | None | dict[str, int | float | None]]]:
        """Minute-by-minute cumulative energy in both directions, up to ten minutes.

        Reads back from timestamp, or from now when it is None. A time without a
        time zone is taken for Japan's, which is what the meter keeps.
        num_of_data_points is how many one-minute data points to ask for,
        1 to 10. Each entry is {'timestamp': datetime, 'cumulative energy':
        {'normal direction': kWh, 'reverse direction': kWh}}, and either
        direction is None when the meter has no value for it.
        """
        if timestamp is None:
            timestamp = now_in_japan()

        req = EchonetProperty(EchonetPropertyCode.historical_cumulative_energy_3)
        with self._history_lock:
            self.set_time_for_historical_data_3(timestamp, num_of_data_points)
            res = self._request_to_get([req])[0]
        self._check_history(req.epc, res.edt, EchonetDataBuilder.build_edata_to_set_time_for_historical_data_3(
            timestamp, num_of_data_points)[:6])
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_historical_cumulative_energy_3,
                                   self.energy_unit,
                                   self.energy_coefficient)

    def set_time_for_historical_data_3(self,
                                       timestamp: datetime.datetime,
                                       num_of_data_points: int = 10,
                                       ) -> None:
        """Choose which time request_to_get() reads history 3 from.

        A time without a time zone is taken for Japan's. num_of_data_points is
        how many one-minute data points, 1 to 10.
        get_historical_cumulative_energy_3() sets what it is given and overwrites
        this.
        """
        edt = EchonetDataBuilder.build_edata_to_set_time_for_historical_data_3(timestamp,
                                                                               num_of_data_points)
        req = EchonetPropertyWithData(EchonetPropertyCode.time_for_historical_data_3, edt)
        with self._history_lock:
            self._request_to_set([req])

    def get_time_for_historical_data_3(self) -> dict[str, datetime.datetime | None | int]:
        """Which time the meter gives history 3 from, and how many points.

        {'timestamp': datetime | None, 'number of data points': int}
        """
        req = EchonetProperty(EchonetPropertyCode.time_for_historical_data_3)
        res = self._request_to_get([req])[0]
        return self._parse_or_wrap(req.epc, res.edt,
                                   EchonetDataParser.parse_time_for_historical_data_3)

    class DayForHistoricalData1(TypedDict, total=False):
        day: int

    class TimeForHistoricalData2(TypedDict, total=False):
        timestamp: datetime.datetime
        num_of_data_points: int

    class TimeForHistoricalData3(TypedDict, total=False):
        timestamp: datetime.datetime
        num_of_data_points: int

    def request_to_set(self,
                       day_for_historical_data_1: DayForHistoricalData1 | None = None,
                       time_for_historical_data_2: TimeForHistoricalData2 | None = None,
                       time_for_historical_data_3: TimeForHistoricalData3 | None = None) -> None:
        """Set several properties in one request.

        Each argument takes what the matching setter takes. Only the ones you pass
        are sent, and passing none sends nothing.
        """
        properties_with_data: list[EchonetPropertyWithData] = []
        if day_for_historical_data_1 is None and time_for_historical_data_2 is None and time_for_historical_data_3 is None:
            return
        if day_for_historical_data_1 is not None:
            edt = EchonetDataBuilder.build_edata_to_set_day_for_historical_data_1(**day_for_historical_data_1)
            properties_with_data.append(EchonetPropertyWithData(EchonetPropertyCode.day_for_historical_data_1, edt))
        if time_for_historical_data_2 is not None:
            edt = EchonetDataBuilder.build_edata_to_set_time_for_historical_data_2(**time_for_historical_data_2)
            properties_with_data.append(EchonetPropertyWithData(EchonetPropertyCode.time_for_historical_data_2, edt))
        if time_for_historical_data_3 is not None:
            edt = EchonetDataBuilder.build_edata_to_set_time_for_historical_data_3(**time_for_historical_data_3)
            properties_with_data.append(EchonetPropertyWithData(EchonetPropertyCode.time_for_historical_data_3, edt))

        with self._history_lock:
            self._request_to_set(properties_with_data)

    def request_to_get(self,
                       properties: set[EchonetPropertyCode]
                       ) -> dict[EchonetPropertyCode | int, Any]:
        """Read several properties in one request.

        Returns each property code with its parsed value, read by the same
        parser its own getter uses. Not always the same value: a getter that
        writes before it reads - the historical ones choose a day or a time
        first - is not doing that here, so what comes back is whatever the
        meter is currently set to give. Until one has been chosen that is a
        history with None for its timestamps.

        An empty set sends nothing and returns an empty dict.
        """
        codes = list(properties)
        if not codes:
            return {}
        for epc in codes:
            if epc not in PARSER_MAP:
                raise MomongaRuntimeError('There is no parser for EPC %s.' % _in_hex(epc))
        results = self._request_to_get([EchonetProperty(epc) for epc in codes])
        parsed_results: dict[EchonetPropertyCode | int, Any] = {}
        for r in results:
            parser = PARSER_MAP[r.epc]  # the answer has the codes that were asked for
            if parser in ENERGY_PARSERS:
                parsed_results[r.epc] = self._parse_or_wrap(
                    r.epc, r.edt, parser, self.energy_unit, self.energy_coefficient)
            else:
                parsed_results[r.epc] = self._parse_or_wrap(r.epc, r.edt, parser)

        return parsed_results
