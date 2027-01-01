import builtins
import functools
import logging
import threading
import queue
import time

from collections.abc import Callable
from types import TracebackType
from typing import Any, Self

from .momonga_echonet_enum import ECHONET_ESV_OFFSET, EchonetServiceCode
from .momonga_exception import (MomongaNeedToReopen,
                                MomongaRuntimeError,
                                MomongaSkCommandCancelled,
                                MomongaSkCommandExecutionFailure,
                                MomongaSkJoinFailure,
                                MomongaSkScanFailure,
                                MomongaValueError,
                                MomongaXmitTimeout)
from .momonga_device import parse_sk_line
from .momonga_response import SkEventNum, SkParsedEvent, SkParsedRxUdp
from .momonga_sk_wrapper import DEFAULT_SKSENDTO_SEC, MomongaSkWrapper, PUBLISHER_STOPPED

logger = logging.getLogger(__name__)


class _SessionEnded:
    def __repr__(self) -> str:
        return 'SESSION_ENDED'


SESSION_ENDED = _SessionEnded()


class _StopReceiver:
    def __repr__(self) -> str:
        return '_STOP_RECEIVER'


_STOP_RECEIVER = _StopReceiver()

_REJOIN_LOCK_LIMIT = 120

# how long one SKJOIN attempt may take; the rejoin's budget is this times the
# number of attempts the caller asked for
_REJOIN_ATTEMPT_LIMIT = 60

_SKTERM_LIMIT = 30

_RECEIVER_JOIN_LIMIT = 30

_GATE_WAIT_TIMEOUT = 60
_GATE_WAIT_RETRY_LIMIT = 60
GATE_WAIT_LIMIT = _GATE_WAIT_TIMEOUT * _GATE_WAIT_RETRY_LIMIT


def _capped_wait(deadline: float | None, cap: int | float) -> int | float:
    if deadline is None:
        return cap
    return min(cap, max(0.0, deadline - time.monotonic()))


def _deadline_passed(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def require_count(name: str, value: object) -> None:
    if not isinstance(value, int) or value < 1:
        raise MomongaValueError('%s must be a whole number of 1 or more, not %r' % (name, value))


class _Flag:
    """An Event on a lock that may be taken again by the thread that has it.

    A close() in a signal handler runs on top of whatever it interrupted, which
    may be a wait() for this. It shares the lock of those who set it, so that
    nobody waits for it with another one in hand.
    """

    def __init__(self, lock: threading.RLock) -> None:
        self._changed = threading.Condition(lock)
        self._up = True

    def is_set(self) -> bool:
        return self._up

    def set(self) -> None:
        with self._changed:
            self._up = True
            self._changed.notify_all()

    def clear(self) -> None:
        with self._changed:
            self._up = False

    def wait(self, timeout: int | float | None = None) -> bool:
        if self._up:    # nearly always, and then without the lock
            return True
        with self._changed:
            return self._changed.wait_for(self.is_set, timeout)


class MomongaSessionManager:
    def __init__(self,
                 rbid: str,
                 pwd: str,
                 dev: str,
                 baudrate: int = 115200,
                 reset_dev: bool = True,
                 scan_retries: int = 3,
                 join_retries: int = 3,
                 sksendto_sec: int = DEFAULT_SKSENDTO_SEC,
                 ) -> None:
        self.dev = dev
        self.baudrate = baudrate
        self._rbid = rbid
        self._pwd = pwd
        self._reset_dev = reset_dev
        # Zero means never attempting to connect and reporting that the
        # connection failed, which reads as a meter that is not there.
        for name, value in (('scan_retries', scan_retries),
                            ('join_retries', join_retries)):
            require_count(name, value)
        self._scan_retries = scan_retries
        self._join_retries = join_retries

        # the following value will be set a pyserial object.
        self.skw = MomongaSkWrapper(dev, baudrate, sksendto_sec)

        # the following values will be set by open() with skscan().
        self._smart_meter_mac: bytes | None = None
        self.smart_meter_addr: str | None = None
        self.channel: int | None = None
        self.pan_id: bytes | None = None

        # the following values will be set by open() with skjoin().
        self.session_established = False
        self._receiver_th: threading.Thread | None = None
        self.receiver_exception: Exception | None = None
        self._gate_lock = threading.RLock()
        self._session_available = True
        self._rate_ok = True
        self._xmit_allowed = _Flag(self._gate_lock)
        self._rejoin_lock = threading.Lock()
        self._closing = False
        self._close_lock = threading.RLock()
        self._close_running = False  # only looked at with the lock held
        self._closes = 0
        self._close_due = False
        # tells an opening that it is not wanted any more, and goes on telling
        # it: _closing says only what this object was last asked to do
        self.should_stop: Callable[[], bool] | None = None
        self.skw.should_stop = self._is_closing

        self.on_meter_frame: Callable[[SkParsedRxUdp], None] | None = None

        # Queue has a lock that a close() in a signal handler would wait for, in the
        # very thread that holds it. A SimpleQueue may be put to at any moment
        self._pkt_sbsc_q: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self.recv_q: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self.notif_q: queue.SimpleQueue[Any] = queue.SimpleQueue()

    def __enter__(self) -> Self:
        return self.open()

    def __exit__(self,
                 type: builtins.type[BaseException] | None,
                 value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        self.close()

    @property
    def _meter_addr(self) -> str:
        if self.smart_meter_addr is None:
            raise MomongaRuntimeError('The smart meter has not been found yet.')
        return self.smart_meter_addr

    def open(self) -> Self:
        logger.info('Opening a Momonga session...')
        with self._close_lock:  # let a close() that is still at it finish
            if self._close_due:
                # somebody was about to, and would take this session for the one
                # that was meant
                try:
                    self._close()
                except Exception as e:
                    logger.warning('Failed to close the previous session. %s: %s',
                                   type(e).__name__, e)
            self._closing = False
        try:
            self._raise_if_closing()
            self.skw.open()
            # a close() that came while the port was opening had nothing to cancel
            self._raise_if_closing()

            if self._reset_dev:
                # to reset the specified wi-sun module.
                self.skw.skreset()

            # to show the rssi of the received packets.
            try:
                self.skw.sksreg('SA2', '1')
            except MomongaSkCommandExecutionFailure as e:
                # not in the register list of the BP35A1 command reference
                logger.info('The module does not take SKSREG SA2, so link quality'
                            ' may not be available. %s', e)

            # scanning a PAN from here.
            # to set a route b id.
            self.skw.sksetrbid(self._rbid)
            # to set a password.
            self.skw.sksetpwd(self._pwd)
            logger.info('The Route-B ID and the password were registered.')
            try:
                logger.info('Scanning PAN channels...')
                scan_res = self.skw.skscan(retry=self._scan_retries)
                logger.info('A PAN was found.')
            except MomongaSkScanFailure as e:
                logger.error('Gave up looking for a PAN. Check the device location and Route-B ID. Then try again.')
                raise MomongaSkScanFailure('Gave up looking for a PAN. Check the device location and Route-B ID. Then try again.') from e
            self._smart_meter_mac = scan_res.mac_addr
            self.channel = scan_res.channel
            self.pan_id = scan_res.pan_id
            self.smart_meter_addr = self.skw.skll64(scan_res.mac_addr).ip6_addr

            # joining a PAN from here.
            logger.info('Joining the PAN...')
            # to set a channel.
            self.skw.sksreg('S2', self.channel)
            # to set a pan id.
            self.skw.sksreg('S3', self.pan_id)
            # to establish a pana session.
            try:
                self.skw.skjoin(self._meter_addr, retry=self._join_retries)
                self.session_established = True
                logger.info('A PANA session has been established.')
            except MomongaSkJoinFailure as e:
                logger.error('Gave up establishing a PANA session. Check the Route-B ID and password. Then try again.')
                raise MomongaSkJoinFailure('Gave up establishing a PANA session. Check the Route-B ID and password. Then try again.') from e

            self._pkt_sbsc_q = queue.SimpleQueue()
            while not self.recv_q.empty():
                self.recv_q.get()
            # a new queue rather than an emptied one: a reader of the last session
            # may still be passing SESSION_ENDED on to the next reader there
            self.notif_q = queue.SimpleQueue()

            self.receiver_exception = None
            self._receiver_th = threading.Thread(target=self._receiver, daemon=True)
            self.skw.subscribers.update({'pkt_sbsc_q': self._pkt_sbsc_q})
            self._receiver_th.start()
            self._raise_if_closing()

            logger.info('A Momonga session is open.')
            return self
        except BaseException as e:  # an interrupt must not leave the session up either
            cut_short = self._is_closing() and not isinstance(e, MomongaSkCommandCancelled)
            logger.error('Could not open a Momonga session. %s: %s', type(e).__name__, e)
            try:
                self._close()
            except Exception as err:
                logger.warning('Failed to close the session that could not be opened. %s: %s',
                               type(err).__name__, err)
            if cut_short and isinstance(e, Exception):
                # whatever the port says when it is closed in the middle of a call
                raise MomongaSkCommandCancelled('The session was closed while it was'
                                                ' being opened.') from e
            raise

    def _is_closing(self) -> bool:
        return self._closing or (self.should_stop is not None and self.should_stop())

    def _raise_if_closing(self) -> None:
        if self._is_closing():
            raise MomongaSkCommandCancelled('The session was closed while it was being opened.')

    def close(self) -> None:
        self._close(self._closes)

    def close_later(self) -> Callable[[], None]:
        """What close() would do now, to be called when there is time for it."""
        rest = functools.partial(self._close, self._closes)
        self._close_due = True
        return rest

    def _close(self, closes: int | None = None) -> None:
        """Close, or leave it at that if somebody did since there had been closes.

        What is open by the time this one's turn comes was opened after that. An
        opening that clears up after itself has no such way out: it may have gone
        on past the steps of the close() that ended it.
        """
        logger.info('Closing the Momonga session...')
        with self._close_lock:
            if self._close_running:  # by a signal handler, on top of a close()
                return
            if closes is not None and self._closes != closes:
                return
            self._close_running = True
            self._close_due = False
            try:
                self._close_locked()
            finally:
                self._close_running = False
                self._closes += 1
        logger.info('The Momonga session is closed.')

    def _close_locked(self) -> None:
        # each step is taken whatever became of the one before it. Terminating
        # can take half a minute, which is when an impatient Ctrl-C arrives
        self._closing = True
        try:
            self._terminate_session()
        finally:
            try:
                self.skw.cancel_commands()
                self._stop_receiver()
            finally:
                self._force_open_gates()
                self._announce_the_end()
                self.skw.close()

    def _terminate_session(self) -> None:
        rejoin_lock_acquired = self._rejoin_lock.acquire(timeout=_REJOIN_LOCK_LIMIT)
        if not rejoin_lock_acquired:
            logger.warning('Failed to acquire "_rejoin_lock".')

        try:
            if self.session_established:
                self.session_established = False
                logger.info('Terminating the PANA session...')
                self.skw.skterm(deadline=time.monotonic() + _SKTERM_LIMIT)
        except Exception as e:
            logger.warning('Failed to terminate the PANA session. %s: %s', type(e).__name__, e)
        finally:
            if rejoin_lock_acquired:
                self._rejoin_lock.release()

    def _stop_receiver(self) -> None:
        if self._receiver_th is not None:
            # to close the receiver thread, also if it is only about to be started
            self._pkt_sbsc_q.put(_STOP_RECEIVER)
            if self._receiver_th.is_alive():
                self._receiver_th.join(timeout=_RECEIVER_JOIN_LIMIT)
                if self._receiver_th.is_alive():
                    logger.warning('The packet receiver is still running. It is inside'
                                   ' on_meter_frame and will stop when that returns.')
            self._receiver_th = None

        if self.skw.subscribers.get('pkt_sbsc_q') is not None:
            self.skw.subscribers.pop('pkt_sbsc_q')

    def _announce_the_end(self) -> None:
        self.notif_q.put(SESSION_ENDED)
        self.recv_q.put(SESSION_ENDED)

    def _receiver(self) -> None:
        logger.debug('A packet receiver has been started.')
        pkt_sbsc_q = self._pkt_sbsc_q
        try:
            while True:
                raw = pkt_sbsc_q.get()
                if raw is _STOP_RECEIVER:
                    break
                if raw is PUBLISHER_STOPPED:
                    cause = self.skw.publisher_exception
                    raise MomongaNeedToReopen('The packet publisher has stopped.%s'
                                              ' Close Momonga and open it again.'
                                              % ('' if cause is None else ' %s: %s.'
                                                 % (type(cause).__name__, cause))) from cause

                parsed = parse_sk_line(raw, self.skw.device_strategy)

                if isinstance(parsed, SkParsedEvent):
                    num = parsed.num
                    if num == SkEventNum.session_lifetime:
                        logger.debug('The PANA session lifetime has expired.')
                        self._close_session_gate()
                    elif num == SkEventNum.rejoin_failed:
                        logger.warning('Could not rejoin the PAN.')
                        # requests wait for the rejoin below rather than failing
                        self._close_session_gate()
                        if not self._rejoin_lock.acquire(timeout=_REJOIN_LOCK_LIMIT):
                            logger.warning('Gave up rejoining the PAN. The session is being closed.')
                            continue
                        try:
                            if self.session_established:
                                self.session_established = False
                                try:
                                    self.skw.skjoin(
                                        self._meter_addr,
                                        retry=self._join_retries,
                                        deadline=time.monotonic()
                                        + self._join_retries * _REJOIN_ATTEMPT_LIMIT,
                                        should_stop=lambda: self._closing)
                                except MomongaSkCommandCancelled:
                                    logger.debug('The session is being closed;'
                                                 ' giving up the rejoin.')
                                except MomongaSkJoinFailure as e:
                                    logger.error('%s Close Momonga and open it again.', e)
                                    raise MomongaNeedToReopen('%s Close Momonga and open it again.' % (e)) from e
                        finally:
                            self._rejoin_lock.release()
                    elif num == SkEventNum.rejoined:
                        logger.debug('Successfully rejoined the PAN.')
                        if not self._rejoin_lock.acquire(timeout=_REJOIN_LOCK_LIMIT):
                            logger.warning('Could not acquire "_rejoin_lock"'
                                           ' to mark the session as established.')
                            continue
                        try:
                            if self._closing:
                                logger.debug('The session is being closed;'
                                             ' ignoring the rejoined event.')
                                continue
                            self.session_established = True
                        finally:
                            self._rejoin_lock.release()
                        self._open_session_gate()
                    elif num == SkEventNum.rate_limit_exceeded:
                        logger.warning('The transmission rate limit has been exceeded.')
                        self._close_rate_gate()
                    elif num == SkEventNum.rate_limit_released:
                        logger.debug('The transmission rate limit has been released.')
                        self._open_rate_gate()
                    elif num == SkEventNum.session_end_requested:
                        logger.warning('The smart meter asked to end the PANA session.')
                    elif num == SkEventNum.session_closed:
                        self._close_session_gate()
                        logger.debug('The PANA session has been closed successfully.')
                    elif num == SkEventNum.session_closed_unanswered:
                        self._close_session_gate()
                        logger.warning('The PANA session ended without an answer from the smart meter.')
                    elif num == SkEventNum.tx_done and self._last_sent_a_reply():
                        # not for the request that may be waiting: it would take
                        # a failure for its own and send again
                        logger.debug('The module is done with an INFC_Res: %s', parsed.param)
                    elif num in (SkEventNum.tx_done, SkEventNum.neighbor_discovery):
                        if not self._is_restricted_to_xmit():
                            self.recv_q.put(parsed)

                elif isinstance(parsed, SkParsedRxUdp):
                    if parsed.src_addr == self.smart_meter_addr and self.on_meter_frame is not None:
                        # A slow callback delays all subsequent EVENT processing (e.g. EVENT 32/33).
                        try:
                            self.on_meter_frame(parsed)
                        except Exception as e:
                            logger.error('on_meter_frame raised an exception. %s: %s', type(e).__name__, e)

                elif raw.startswith('ERXUDP'):
                    logger.warning('Received an ERXUDP line that could not be read (%d fields). Discarding.',
                                   len(raw.split()))

        except Exception as e:
            logger.error('An exception was raised from the receiver thread. %s: %s', type(e).__name__, e)
            self.receiver_exception = e
            self._announce_the_end()
            self._force_open_gates()  # whoever waits there finds the exception

        logger.debug('The packet receiver has been stopped.')

    def _last_sent_a_reply(self) -> bool:
        sent = self.skw.last_payload
        return (isinstance(sent, bytes) and len(sent) > ECHONET_ESV_OFFSET
                and sent[ECHONET_ESV_OFFSET] == EchonetServiceCode.infc_res)

    def raise_if_receiver_died(self) -> None:
        if self.receiver_exception is not None:
            logger.error('Got an exception from the receiver thread. %s: %s', type(self.receiver_exception).__name__, self.receiver_exception)
            raise MomongaNeedToReopen('Got an exception from the receiver thread. %s: %s'
                                      % (type(self.receiver_exception).__name__,
                                         self.receiver_exception)) from self.receiver_exception

    # Design note: the transmission gate is an optimization, not a correctness guarantee.
    # There is an intentional check-then-act race window between _xmit_allowed.wait() and
    # sksendto(): the gate may close (e.g. EVENT 29 arrives) after the check but before
    # the send.  Plugging this window with a send-hold lock is not feasible — PANA session
    # state and rate limiting live in the SK module firmware and cannot be controlled
    # atomically from Python.  Correctness is instead guaranteed by EVENT 21 result
    # handling and the retry loop in _request_locked(): a failed or timed-out send is
    # simply retried.  The gate's value is reducing unnecessary sends during known-bad
    # states, not providing atomicity.
    def xmitter(self,
                data: bytes,
                timeout: int | float | None = None,
                ) -> None:
        xmit_retry_limit      = 3
        gate_wait_retry_limit = _GATE_WAIT_RETRY_LIMIT
        gate_wait_timeout     = _GATE_WAIT_TIMEOUT
        xmit_retry_interval   = 3
        xmitted = False
        deadline = None if timeout is None else time.monotonic() + timeout
        self.raise_if_receiver_died()
        for _ in range(xmit_retry_limit):
            logger.debug('Waiting for transmission gate to open.')
            allowed = False
            for r in range(gate_wait_retry_limit):
                allowed = self._xmit_allowed.wait(timeout=_capped_wait(deadline, gate_wait_timeout))
                if allowed:
                    break
                self.raise_if_receiver_died()
                if _deadline_passed(deadline):
                    logger.debug('The transmission gate did not open within the given time.')
                    raise MomongaXmitTimeout('The transmission gate did not open within %s seconds.' % (timeout))
                logger.warning('Transmission gate is still closed. (%d/%d)', r + 1, gate_wait_retry_limit)

            if not allowed:
                logger.error('Transmission rights could not be acquired. Close Momonga and open it again.')
                raise MomongaNeedToReopen('Transmission rights could not be acquired. Close Momonga and open it again.')
            else:
                logger.debug('Transmission gate is open.')
                self.raise_if_receiver_died()

            try:
                if not self.session_established:
                    logger.error('Tried to transmit a packet, but no PANA session was established.')
                    raise MomongaNeedToReopen('No PANA session established. Close Momonga and open it again.')
                if deadline is None:
                    self.skw.sksendto(self._meter_addr, data)
                else:
                    self.skw.sksendto(self._meter_addr, data, deadline=deadline)
                xmitted = True
                break
            except MomongaSkCommandExecutionFailure as e:
                logger.warning('Failed to transmit a packet: %s', e)
            except MomongaSkCommandCancelled:
                raise
            except MomongaNeedToReopen as e:
                if _deadline_passed(deadline):
                    logger.debug('Could not transmit a packet within the given time.')
                    raise MomongaXmitTimeout('Could not transmit a packet within %s seconds.' % (timeout)) from e
                raise
            except Exception as e:
                logger.warning('An error occurred while transmitting a packet. %s: %s', type(e).__name__, e)
            if _deadline_passed(deadline):
                logger.debug('Could not transmit a packet within the given time.')
                raise MomongaXmitTimeout('Could not transmit a packet within %s seconds.' % (timeout))
            time.sleep(_capped_wait(deadline, xmit_retry_interval))
        if not xmitted:
            logger.error('Could not transmit a packet. Close Momonga and open it again.')
            raise MomongaNeedToReopen('Could not transmit a packet. Close Momonga and open it again.')

    def _close_session_gate(self) -> None:
        with self._gate_lock:
            self._session_available = False
            self._xmit_allowed.clear()
        logger.debug('Session gate closed.')

    def _open_session_gate(self) -> None:
        with self._gate_lock:
            self._session_available = True
            if self._rate_ok:
                self._xmit_allowed.set()
                logger.debug('Both gates open; transmission allowed.')
            else:
                logger.debug('Session gate opened but rate gate still closed.')

    def _close_rate_gate(self) -> None:
        with self._gate_lock:
            self._rate_ok = False
            self._xmit_allowed.clear()
        logger.debug('Rate gate closed.')

    def _open_rate_gate(self) -> None:
        with self._gate_lock:
            self._rate_ok = True
            if self._session_available:
                self._xmit_allowed.set()
                logger.debug('Both gates open; transmission allowed.')
            else:
                logger.debug('Rate gate opened but session gate still closed.')

    def _force_open_gates(self) -> None:
        with self._gate_lock:
            self._session_available = True
            self._rate_ok = True
            self._xmit_allowed.set()
        logger.debug('All gates forcibly opened.')

    def _is_restricted_to_xmit(self) -> bool:
        return not self._xmit_allowed.is_set()
