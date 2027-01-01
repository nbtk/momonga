"""
Everybody waiting on a session hears that it is over.

Run:
  python -m unittest tests/test_receiver_end_unit.py -v
"""
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from momonga.momonga import Momonga
from momonga.momonga_device import BP35C2Strategy
from momonga.momonga_exception import (MomongaNeedToReopen, MomongaSkCommandCancelled,
                                       MomongaSkJoinFailure)
from momonga.momonga_session_manager import MomongaSessionManager
from momonga.momonga_sk_wrapper import PUBLISHER_STOPPED
from tests._timebox import TimeBoxedTestCase

ADDR = 'FE80:0000:0000:0000:0000:0000:0000:0001'


def _make_sm():
    sm = MomongaSessionManager('', '', '/dev/ttyUSB0')
    sm.smart_meter_addr = ADDR
    sm.session_established = True
    sm.skw = MagicMock()
    sm.skw.subscribers = {}
    sm.skw.device_strategy = BP35C2Strategy()
    return sm


def _start_receiver(sm):
    sm._receiver_th = threading.Thread(target=sm._receiver, daemon=True)
    sm._receiver_th.start()


class TestEveryWaiterHearsIt(TimeBoxedTestCase):

    def test_all_readers_of_notifications(self):
        sm = _make_sm()
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo.is_open, mo.session_manager = True, sm
        readers = [threading.Thread(target=mo.get_notification, daemon=True) for _ in range(3)]
        for r in readers:
            r.start()
        time.sleep(0.05)

        sm.close()
        for r in readers:
            r.join(3)

        self.assertEqual([r.is_alive() for r in readers], [False] * 3)

    def test_a_sender_waiting_at_the_gate(self):
        sm = _make_sm()
        _start_receiver(sm)
        sm._close_session_gate()
        out = []

        def send():
            try:
                sm.xmitter(b'\x00', timeout=60)
            except Exception as e:
                out.append(e)

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        time.sleep(0.05)
        sm._pkt_sbsc_q.put(PUBLISHER_STOPPED)
        sender.join(3)

        self.assertIsInstance(out[0], MomongaNeedToReopen)
        sm.skw.sksendto.assert_not_called()

    def test_a_request_waiting_for_its_answer(self):
        sm = _make_sm()
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo.is_open, mo.session_manager = True, sm
        _start_receiver(sm)
        started = time.monotonic()
        threading.Timer(0.1, lambda: sm._pkt_sbsc_q.put(PUBLISHER_STOPPED)).start()

        with self.assertRaises(MomongaNeedToReopen):
            mo.get_instantaneous_power()

        self.assertLess(time.monotonic() - started, 3)


class TestARejoinThatStartsWithoutAnExpiry(TimeBoxedTestCase):

    def test_senders_wait_for_it_instead_of_failing(self):
        sm = _make_sm()
        joining, held = threading.Event(), threading.Event()
        self.addCleanup(held.set)

        def skjoin(*_args, **_kwargs):
            joining.set()
            held.wait(10)
            sm._pkt_sbsc_q.put('EVENT 25 %s 0' % ADDR)

        sm.skw.skjoin = skjoin
        _start_receiver(sm)
        sm._pkt_sbsc_q.put('EVENT 24 %s 0' % ADDR)
        self.assertTrue(joining.wait(5))

        sender = threading.Thread(target=lambda: sm.xmitter(b'\x00', timeout=20), daemon=True)
        sender.start()
        time.sleep(0.1)
        sm.skw.sksendto.assert_not_called()
        held.set()
        sender.join(5)

        sm.skw.sksendto.assert_called_once()

    def test_one_that_fails_is_reported(self):
        sm = _make_sm()
        sm.skw.skjoin.side_effect = MomongaSkJoinFailure('no')
        _start_receiver(sm)
        sm._pkt_sbsc_q.put('EVENT 24 %s 0' % ADDR)
        sm._receiver_th.join(5)
        with self.assertRaises(MomongaNeedToReopen):
            sm.xmitter(b'\x00', timeout=20)


class TestEventsOfTheSessionsEnd(TimeBoxedTestCase):

    def _after(self, event):
        sm = _make_sm()
        _start_receiver(sm)
        with self.assertLogs('momonga.momonga_session_manager', 'DEBUG') as logs:
            sm._pkt_sbsc_q.put('%s %s 0' % (event, ADDR))
            sm._pkt_sbsc_q.put('EVENT 33 %s 0' % ADDR)   # so the one before has been dealt with
            deadline = time.monotonic() + 5
            while 'released' not in ''.join(logs.output) and time.monotonic() < deadline:
                time.sleep(0.01)
        return sm, logs.output

    def test_a_request_to_end_it_is_noted_and_nothing_else(self):
        # what follows it is not documented, so sending goes on being tried
        sm, logs = self._after('EVENT 26')
        self.assertTrue(sm._xmit_allowed.is_set())
        self.assertTrue(any('asked to end' in line for line in logs))

    def test_an_end_answered_or_not_stops_sending(self):
        for event in ('EVENT 27', 'EVENT 28'):
            with self.subTest(event=event):
                sm, _ = self._after(event)
                self.assertFalse(sm._xmit_allowed.is_set())


class TestAnOpeningNotices(TimeBoxedTestCase):
    """A close() that lands between two commands has nothing to cancel."""

    def _commands_when_closed(self, command=None):
        sm = _make_sm()
        sm.skw.skll64.return_value = MagicMock(ip6_addr=ADDR)
        closed = threading.Event()
        sm.should_stop = closed.is_set
        if command is None:
            closed.set()
        else:
            getattr(sm.skw, command).side_effect = lambda *_a, **_k: closed.set()
        with self.assertLogs('momonga.momonga_session_manager', 'ERROR'), \
             self.assertRaises(MomongaSkCommandCancelled):
            sm.open()
        self.assertIsNone(sm._receiver_th)
        return [c[0] for c in sm.skw.method_calls]

    def test_before_the_port_is_opened(self):
        self.assertNotIn('open', self._commands_when_closed())

    def test_once_the_port_is_open(self):
        commands = self._commands_when_closed('open')
        self.assertFalse({'skreset', 'sksreg', 'skscan'} & set(commands), commands)

    def test_once_the_session_is_up(self):
        self.assertIn('skterm', self._commands_when_closed('skjoin'))

    def test_the_next_session_has_its_own_queue_of_notifications(self):
        sm = _make_sm()
        sm.skw.skll64.return_value = MagicMock(ip6_addr=ADDR)
        queues = []
        for _ in range(2):
            sm.open()
            queues.append(sm.notif_q)
            sm.close()
        self.assertIsNot(queues[0], queues[1])


class TestClosingFromTwoThreads(TimeBoxedTestCase):

    def _a_close_stuck_at_the_port(self, sm):
        at_the_port, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        sm.skw.close.side_effect = lambda: at_the_port.set() or go_on.wait(5)
        th = threading.Thread(target=sm.close, daemon=True)
        th.start()
        self.assertTrue(at_the_port.wait(5))
        return th, go_on

    def test_one_that_had_to_wait_leaves_it_at_that(self):
        # what is open when its turn comes was opened after it was called
        sm = _make_sm()
        first, go_on = self._a_close_stuck_at_the_port(sm)
        lock, waiting = sm._close_lock, threading.Event()
        sm._close_lock = MagicMock()
        sm._close_lock.__enter__.side_effect = lambda: waiting.set() or lock.acquire()
        sm._close_lock.__exit__.side_effect = lambda *_: lock.release()
        second = threading.Thread(target=sm.close, daemon=True)
        second.start()
        self.assertTrue(waiting.wait(5))
        go_on.set()
        first.join(5)
        second.join(5)
        self.assertEqual(sm.skw.close.call_count, 1)
        sm.close()
        self.assertEqual(sm.skw.close.call_count, 2)

    def test_an_opening_clears_up_what_it_made_after_the_close_had_passed(self):
        sm = _make_sm()
        sm.skw.skll64.return_value = MagicMock(ip6_addr=ADDR)
        receivers = []

        def closed_meanwhile(*_args, **_kwargs):
            _, go_on = self._a_close_stuck_at_the_port(sm)
            threading.Timer(0.2, go_on.set).start()

        sm.skw.skjoin.side_effect = closed_meanwhile
        start = threading.Thread.start

        def watched(th):
            if th.name.endswith('(_receiver)'):
                receivers.append(th)
            start(th)

        with patch.object(threading.Thread, 'start', watched), self.assertRaises(MomongaSkCommandCancelled):
            sm.open()
        self.assertEqual(len(receivers), 1)
        receivers[0].join(5)
        self.assertFalse(receivers[0].is_alive())

    def test_they_do_not_trip_over_each_other(self):
        for _ in range(20):
            sm = _make_sm()
            _start_receiver(sm)
            failed = []

            def close(sm=sm, failed=failed):
                try:
                    sm.close()
                except Exception as e:
                    failed.append(e)

            threads = [threading.Thread(target=close, daemon=True) for _ in range(4)]
            with patch('momonga.momonga_session_manager.logger'):
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(5)
            self.assertEqual(failed, [])


if __name__ == '__main__':
    unittest.main()
