"""
Who decides whether there is a session: the caller, and the last word wins.

A request that recovers on its own, a reopen() from another thread and the
close() that ends it all used to act on the session without regard to each
other, so a closed Momonga could come back by itself and keep the port.

Run:
  python -m unittest tests/test_session_ownership_unit.py -v
"""
import asyncio
import contextlib
import gc
import itertools
import queue
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import serial

import momonga
from momonga import AsyncMomonga, Momonga
from momonga.momonga_exception import (MomongaError, MomongaNeedToReopen, MomongaRuntimeError,
                                       MomongaSkCommandCancelled,
                                       MomongaSkScanFailure, MomongaValueError)
from momonga.momonga_sk_wrapper import MomongaSkWrapper
from tests._fake_module import FakeModule, without_the_wait_for_a_real_port
from tests._timebox import TimeBoxedAsyncTestCase, TimeBoxedTestCase


AN_INF = b'\x10\x81\x00\x01\x02\x88\x01\x05\xff\x01\x73\x01\xe7\x04\x00\x00\x00\x07'


def _until(condition, seconds=10):
    give_up = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > give_up:
            raise AssertionError('it never came to that')
        time.sleep(0.01)


def _waiting_its_turn(mo, call):
    """Run it in a thread, and come back once it has found the lock taken."""
    lock, waiting = mo._reopen_lock, threading.Event()

    class Watched:
        def acquire(self, blocking=True):
            if blocking:
                waiting.set()
            return lock.acquire(blocking=blocking)

        def release(self):
            lock.release()

        __enter__ = acquire

        def __exit__(self, *_exc):
            lock.release()

    mo._reopen_lock = Watched()
    th, out = _in_thread(call)
    if not waiting.wait(5):
        raise AssertionError('it did not have to wait')
    return th, out


def _in_thread(call):
    out = []

    def run():
        try:
            out.append(call())
        except BaseException as e:
            out.append(e)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, out


class _WithAModule:

    def setUp(self):
        super().setUp()
        self.enterContext(without_the_wait_for_a_real_port())

    def _module(self):
        module = FakeModule()
        self.addCleanup(module.stop)
        return module

    def _momonga(self, module, cls=Momonga, **kwargs):
        mo = cls('ID', 'PW', module.url, scan_retries=1, **kwargs)
        mo.internal_xmit_interval = 0
        mo.recv_timeout = 0.3
        mo.xmit_retries = 2
        self.addCleanup(getattr(mo, '_sync', mo).close)
        return mo


class TestAClosedMomongaStaysClosed(_WithAModule, TimeBoxedTestCase):

    def test_close_ends_a_recovery_waiting_for_its_next_attempt(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=itertools.repeat(0.2))
        mo.open()
        module.meter_silent, module.pan_found = True, False
        th, out = _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSCAN') >= 2)

        mo.close()
        th.join(10)

        self.assertFalse(th.is_alive())
        self.assertIsInstance(out[0], MomongaNeedToReopen)
        scans = module.count('SKSCAN')
        time.sleep(0.6)
        self.assertEqual(module.count('SKSCAN'), scans)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_close_cuts_a_long_delay_short(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[3600])
        mo.open()
        module.meter_silent = True
        th, out = _in_thread(mo.get_instantaneous_power)
        _until(lambda: mo._life.rebuilders)

        mo.close()
        th.join(5)

        self.assertFalse(th.is_alive())
        self.assertIsInstance(out[0], MomongaNeedToReopen)

    def test_close_during_open_cancels_it(self):
        module = self._module()
        module.hook = lambda name: '' if name == 'SKSCAN' else None
        mo = self._momonga(module)
        th, out = _in_thread(mo.open)
        _until(lambda: module.count('SKSCAN') == 1)

        mo.close()
        th.join(10)

        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_it_can_be_opened_again_afterwards(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0])
        mo.open()
        mo.close()

        mo.open()

        self.assertEqual(mo.get_instantaneous_power(), 500)

    def test_a_request_waiting_for_its_answer_ends_with_the_session(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        module.meter_silent, mo.recv_timeout = True, 20
        sent = module.count('SKSENDTO')
        th, out = _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSENDTO') > sent)

        mo.close()
        th.join(5)

        self.assertFalse(th.is_alive())
        self.assertIsInstance(out[0], MomongaNeedToReopen)


class TestACloseThatLandsBetweenTwoSteps(_WithAModule, TimeBoxedTestCase):
    """Opening goes through several layers, and close() has to count in each."""

    def test_while_the_port_is_being_opened(self):
        module = self._module()
        mo = self._momonga(module)
        skw = mo.session_manager.skw
        real = skw.open
        with patch.object(skw, 'open', lambda: (real(), mo.close())):
            with self.assertRaises(MomongaSkCommandCancelled):
                mo.open()
        self.assertEqual(module.count('SKSCAN'), 0)
        _until(lambda: module.connected == 0)

    def test_when_the_port_complains_about_being_closed(self):
        mo = self._momonga(self._module())

        def scan(**_kwargs):
            mo.close()
            raise TypeError('a file descriptor that is None')

        with patch.object(mo.session_manager.skw, 'skscan', scan):
            with self.assertRaises(MomongaSkCommandCancelled) as caught:
                mo.open()
        self.assertIsInstance(caught.exception.__cause__, TypeError)

    def test_the_same_complaint_is_passed_on_if_nobody_closed_it(self):
        mo = self._momonga(self._module())
        with patch.object(mo.session_manager.skw, 'skscan', side_effect=TypeError('a bug')):
            with self.assertRaises(TypeError):
                mo.open()

    def test_when_the_session_is_up_but_not_yet_in_use(self):
        module = self._module()
        mo = self._momonga(module)
        real = mo.session_manager.open

        def open_then_close():
            real()
            mo._life.over = True

        with patch.object(mo.session_manager, 'open', open_then_close):
            with self.assertRaises(MomongaSkCommandCancelled):
                mo.open()
        self.assertEqual(module.count('SKSENDTO'), 0)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_after_the_last_question_of_the_opening(self):
        module = self._module()
        mo = self._momonga(module)
        with patch.object(mo, '_init_energy_unit', lambda: setattr(mo._life, 'over', True)):
            with self.assertRaises(MomongaSkCommandCancelled):
                mo.open()
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)


class TestAnOpeningOverAnOpenSession(_WithAModule, TimeBoxedTestCase):

    def test_the_old_one_is_not_offered_while_it_goes(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        seen = []
        module.hook = lambda name: seen.append(mo.is_open) if name == 'SKTERM' else None
        mo.open()
        self.assertEqual(seen, [False])
        self.assertTrue(mo.is_open)


class TestTheLastWordIsTheLastCall(_WithAModule, TimeBoxedTestCase):
    """What close() has ended stays ended when Momonga is opened again at once.

    The thread it ended is still on its way out then, and used to take the new
    session for its own - to close it, or to build another over it."""

    def _works(self, module, mo):
        self.assertTrue(mo.is_open)
        self.assertEqual(mo.get_instantaneous_power(), 500)
        self.assertEqual(module.connected, 1)

    def test_over_an_open_in_its_pause(self):
        module = self._module()
        mo = self._momonga(module)
        mo.internal_xmit_interval = 30
        th, out = _in_thread(mo.open)
        _until(lambda: module.count('SKJOIN') == 1)
        time.sleep(0.1)

        mo.close()
        mo.internal_xmit_interval = 0
        mo.open()

        th.join(5)
        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        self._works(module, mo)

    def test_over_a_recovery_in_its_scan(self):
        for _ in range(3):
            module = self._module()
            mo = self._momonga(module, reopen_delays=[0.05] * 20)
            mo.open()
            module.meter_silent = True
            module.hook = lambda name: '' if name == 'SKSCAN' else None
            th, out = _in_thread(mo.get_instantaneous_power)
            _until(lambda module=module: module.count('SKSCAN') == 2)

            module.meter_silent, module.hook = False, None
            mo.close()
            mo.open()

            th.join(5)
            self.assertIsInstance(out[0], MomongaNeedToReopen)
            time.sleep(0.2)
            self._works(module, mo)
            self.assertEqual(module.count('SKJOIN'), 2)

    def test_over_a_reopen_that_was_waiting_its_turn(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        module.hook = lambda name: '' if name == 'SKSCAN' else None
        first, first_out = _in_thread(mo.reopen)
        _until(lambda: module.count('SKSCAN') == 2)
        second, second_out = _waiting_its_turn(mo, mo.reopen)
        module.hook = None

        mo.close()
        first.join(5)
        second.join(5)

        for out in (first_out, second_out):
            self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        time.sleep(0.2)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_over_a_close_still_saying_goodbye(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        said = threading.Event()

        def slowly(name):
            if name == 'SKTERM':
                said.wait(5)

        module.hook = slowly
        closing, out = _in_thread(mo.close)
        _until(lambda: module.count('SKTERM') == 1)
        opening, opened = _in_thread(mo.open)
        time.sleep(0.1)
        said.set()
        closing.join(10)
        opening.join(10)

        self.assertEqual(out, [None])
        self.assertIs(opened[0], mo)
        self._works(module, mo)

    def test_a_close_while_the_old_session_makes_way(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        said = threading.Event()

        def slowly(name):
            if name == 'SKTERM':
                said.wait(5)

        module.hook = slowly
        opening, out = _in_thread(mo.open)
        _until(lambda: module.count('SKTERM') == 1)
        closing, _ = _in_thread(mo.close)
        time.sleep(0.1)
        said.set()
        closing.join(10)
        opening.join(10)

        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        self.assertEqual(module.count('SKSCAN'), 1)
        _until(lambda: module.connected == 0)

    def test_two_opens_at_once_are_one(self):
        module = self._module()
        mo = self._momonga(module)
        held = threading.Event()

        def slowly(name):
            if name == 'SKSCAN':
                held.wait(5)

        module.hook = slowly
        first, first_out = _in_thread(mo.open)
        _until(lambda: module.count('SKSCAN') == 1)
        second, second_out = _waiting_its_turn(mo, mo.open)
        held.set()
        first.join(10)
        second.join(10)

        self.assertEqual((first_out, second_out), ([mo], [mo]))
        self.assertEqual(module.count('SKJOIN'), 1)
        self._works(module, mo)


class TestWhatBeginsAfterAClose(_WithAModule, TimeBoxedTestCase):
    """It has nothing to do with what was going on before."""

    def _a_recovery_in_its_scan(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0.01] * 1000)
        mo.open()
        module.meter_silent, module.pan_found = True, False
        th, out = _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSCAN') > 2)
        module.hook = lambda name: '' if name == 'SKSCAN' else None
        _until(lambda: module.commands[-1] == 'SKSCAN')
        return module, mo, th, out

    def test_a_request_does_not_bring_the_session_back(self):
        module, mo, th, out = self._a_recovery_in_its_scan()
        closing, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        end = mo._finish_closing

        def slowly(rest):
            closing.set()
            go_on.wait(5)
            end(rest)

        with patch.object(mo, '_finish_closing', slowly):
            closer, _ = _in_thread(mo.close)
            self.assertTrue(closing.wait(5))
            # the recovery has not gone yet, and this is not its business
            asker, asked = _in_thread(mo.get_instantaneous_power)
            asker.join(5)
            go_on.set()
            closer.join(10)
        th.join(10)
        self.assertIs(type(asked[0]), MomongaRuntimeError)
        self.assertIsInstance(out[0], MomongaNeedToReopen)
        _until(lambda: module.connected == 0)

    def test_an_open_that_overtakes_the_close(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        rest = mo._begin_closing()      # and then the thread is slow
        late = []

        def hook(name):
            if name == 'SKSCAN' and not late:
                late.append(_in_thread(rest)[0])

        module.hook = hook
        mo.open()
        late[0].join(10)
        self.assertFalse(late[0].is_alive())
        self.assertTrue(mo.is_open)
        self.assertIsInstance(mo.get_instantaneous_power(), int)
        self.assertEqual(module.connected, 1)
        mo.close()
        _until(lambda: module.connected == 0)

    def test_that_close_failing_is_no_reason_not_to_open(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        rest = mo._begin_closing()
        close = mo.session_manager.skw.close

        def failing():
            close()
            raise OSError('unplugged')

        with patch.object(mo.session_manager.skw, 'close', failing):
            with self.assertLogs('momonga.momonga_session_manager', 'WARNING') as logs:
                mo.open()
        self.assertIn('unplugged', ''.join(logs.output))
        rest()
        self.assertIsInstance(mo.get_instantaneous_power(), int)
        mo.close()

    def test_a_close_that_was_carried_out_is_not_due_any_more(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        sm = mo.session_manager
        with patch.object(sm, '_close_locked', wraps=sm._close_locked) as closed:
            mo.close()
            mo.open()
            self.assertEqual(closed.call_count, 1)
        mo.close()

    def _a_reader_waiting_for(self, mo):
        reader, out = _in_thread(lambda: mo.get_notification(timeout=20))
        time.sleep(0.1)
        self.assertTrue(reader.is_alive())
        return reader, out

    def test_a_reader_is_not_kept_waiting_for_it(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo._life.rebuilders = 1                 # and it is slow to notice
        reader, out = self._a_reader_waiting_for(mo)
        mo.close()
        reader.join(5)
        self.assertIsInstance(out[0], MomongaRuntimeError)

    def test_a_reader_gets_the_session_opened_by_hand(self):
        module = self._module()
        mo = self._momonga(module)
        mo._life.rebuilders = 1
        reader, out = self._a_reader_waiting_for(mo)
        mo.open()
        module.frame(AN_INF)
        reader.join(5)
        self.assertEqual(out[0]['properties'], {0xE7: 7})

    def test_a_reader_hears_when_the_last_attempt_has_failed(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0.5])
        mo.open()
        module.meter_silent, module.pan_found = True, False
        asker, _ = _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSCAN') == 2)
        reader, out = _in_thread(lambda: mo.get_notification(timeout=20))
        asker.join(10)
        reader.join(5)
        self.assertIsInstance(out[0], MomongaNeedToReopen)

    def test_it_is_closed_from_the_moment_the_new_life_begins(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo.is_open, old, seen = True, mo._life, []
        with patch.object(mo, '_finish_closing', lambda _rest: seen.append((mo._life is old, mo.is_open))):
            mo.close()
        self.assertEqual(seen, [(False, False)])
        self.assertTrue(old.over)


class TestACloseOnTopOfTheThreadItCloses(_WithAModule, TimeBoxedTestCase):
    """A signal handler runs in the main thread, whatever that is doing."""

    def test_over_a_close(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        skterm, calls = mo.session_manager.skw.skterm, []

        def interrupted(*args, **kwargs):
            calls.append(1)
            mo.close()
            return skterm(*args, **kwargs)

        with patch.object(mo.session_manager.skw, 'skterm', interrupted):
            th, out = _in_thread(mo.close)
            th.join(5)
        self.assertEqual((out, calls), ([None], [1]))
        _until(lambda: module.connected == 0)

    def test_over_a_reopen(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0.01] * 50)
        mo.open()
        module.meter_silent = True
        build = mo._new_session_manager

        def interrupted():
            module.meter_silent = False
            mo.close()
            return build()

        with patch.object(mo, '_new_session_manager', interrupted):
            th, out = _in_thread(mo.get_instantaneous_power)
            th.join(10)
        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        self.assertEqual(module.count('SKSCAN'), 1)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)


class TestASignalAtTheWorstMoment(_WithAModule, TimeBoxedTestCase):

    def test_as_the_session_is_declared_open(self):
        class Interrupted(Momonga):
            _is_open = False

            @property
            def is_open(self):
                return self._is_open

            @is_open.setter
            def is_open(self, value):
                if value:
                    self.close()
                self._is_open = value

        module = self._module()
        mo = self._momonga(module, Interrupted)
        with self.assertRaises(MomongaSkCommandCancelled):
            mo.open()
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_before_and_after_the_module_is_told_to_send(self):
        # the lock is taken, and nothing else says so
        here = threading.current_thread()
        for step in ('acquire', 'release'):
            with self.subTest(step=step):
                module = self._module()
                mo = self._momonga(module)
                mo.open()
                skw, took = mo.session_manager.skw, []
                lock = skw._cmd_lock

                def interrupted(took=took, mo=mo):
                    if threading.current_thread() is here and not took:
                        took.append(time.monotonic())
                        mo.close()
                        took.append(time.monotonic())

                class Watched:
                    locked = staticmethod(lock.locked)

                    def acquire(self, *args, lock=lock, step=step, interrupted=interrupted, **kwargs):
                        got = lock.acquire(*args, **kwargs)
                        if got and step == 'acquire':
                            interrupted()
                        return got

                    def release(self, lock=lock, step=step, interrupted=interrupted):
                        if step == 'release':
                            interrupted()
                        lock.release()

                skw._cmd_lock = Watched()
                with self.assertRaises(MomongaError):
                    for _ in range(3):
                        mo.get_instantaneous_power()
                self.assertLess(took[1] - took[0], 5)
                _until(lambda module=module: module.connected == 0)

    def test_only_a_command_on_top_of_another_is_cut_short(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        skw = mo.session_manager.skw
        skw.skinfo()
        taken = threading.Event()

        def busy():
            with skw._cmd_lock:
                taken.set()
                time.sleep(1)

        _in_thread(busy)
        self.assertTrue(taken.wait(5))
        skw.skinfo()

    def test_as_the_publisher_is_about_to_start(self):
        module = self._module()
        mo = self._momonga(module)
        start, ends = threading.Thread.start, []

        def interrupted(th):
            if th is mo.session_manager.skw._publisher_th:
                try:
                    mo.close()
                    ends.append(None)
                except Exception as e:
                    ends.append(e)
            start(th)

        with patch.object(threading.Thread, 'start', interrupted), \
             self.assertRaises(MomongaSkCommandCancelled):
            mo.open()
        self.assertEqual(ends, [None])
        _until(lambda: module.connected == 0)

    def test_as_the_receiver_is_about_to_start(self):
        module = self._module()
        mo = self._momonga(module)
        start, receivers = threading.Thread.start, []

        def interrupted(th):
            if th is mo.session_manager._receiver_th:
                receivers.append(th)
                mo.close()
            start(th)

        with patch.object(threading.Thread, 'start', interrupted), \
             self.assertRaises(MomongaSkCommandCancelled):
            mo.open()
        receivers[0].join(5)
        self.assertFalse(receivers[0].is_alive())

    def test_nobody_sees_open_what_is_closed_already(self):
        seen = []

        class Watched(Momonga):
            _is_open = False

            @property
            def is_open(self):
                return self._is_open

            @is_open.setter
            def is_open(self, value):
                seen.append(value)
                self._is_open = value

        module = self._module()
        mo = self._momonga(module, Watched)
        ask = mo._init_energy_unit
        mo._init_energy_unit = lambda: (ask(), _in_thread(mo.close)[0].join(10))
        with self.assertRaises(MomongaSkCommandCancelled):
            mo.open()
        self.assertNotIn(True, seen)

    def test_in_the_middle_of_whatever_the_session_waits_for(self):
        # whatever lock the interrupted thread has there, a close() on top of it
        # must get past
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        sm = mo.session_manager
        self.assertIsInstance(sm.recv_q, queue.SimpleQueue)
        self.assertIsInstance(sm.notif_q, queue.SimpleQueue)
        self.assertIsInstance(sm._pkt_sbsc_q, queue.SimpleQueue)
        self.assertIsInstance(sm.skw.subscribers['cmd_exec_q'], queue.SimpleQueue)
        with patch('momonga.momonga_session_manager._RECEIVER_JOIN_LIMIT', 0.5), \
             sm._gate_lock, sm._xmit_allowed._changed:
            th, _ = _in_thread(sm._close_rate_gate)     # as the receiver does
            time.sleep(0.05)
            begun = time.monotonic()
            mo.close()
            self.assertLess(time.monotonic() - begun, 5)
        th.join(5)
        self.assertFalse(th.is_alive())
        _until(lambda: module.connected == 0)

    def test_while_the_module_is_told_to_send(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        skw, took = mo.session_manager.skw, []
        write = skw._writeline

        def interrupted(line, payload=None):
            write(line, payload)
            if line.startswith('SKSENDTO') and not took:
                took.append(time.monotonic())
                mo.close()
                took.append(time.monotonic())

        with patch.object(skw, '_writeline', interrupted):
            # the answer may be quicker than the close()
            with contextlib.suppress(MomongaNeedToReopen):
                mo.get_instantaneous_power()
        self.assertLess(took[1] - took[0], 5)       # SKTERM is given 30
        _until(lambda: module.connected == 0)

    def test_the_end_is_seen_in_every_slice_of_a_long_wait(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        with mo._until_closed():
            mo.close()
            self.assertIs(mo._closed_during(3600), True)


class TestSeveralRecoveriesAtOnce(_WithAModule, TimeBoxedTestCase):

    def test_a_reader_is_back_as_soon_as_the_session_is(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0.01, 3600])
        mo.open()
        module.meter_silent, module.pan_found = True, False
        slow, _ = _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSCAN') == 2 and mo._life.lost)
        reader, out = _in_thread(lambda: mo.get_notification(timeout=20))
        module.meter_silent, module.pan_found = False, True

        self.assertEqual(mo.get_instantaneous_power(), 500)
        module.frame(AN_INF)
        reader.join(5)
        self.assertTrue(slow.is_alive())        # still in its hour
        self.assertEqual(out[0]['properties'], {0xE7: 7})

    def test_a_session_opened_by_hand_is_left_alone(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0.5])
        mo.open()
        module.meter_silent = True
        th, out = _in_thread(mo.get_instantaneous_power)
        _until(lambda: mo._life.rebuilders)
        module.meter_silent = False
        mo.open()
        th.join(10)
        self.assertEqual(out, [500])
        self.assertEqual(module.count('SKJOIN'), 2)


class TestClosingThePortAtAnAwkwardTime(_WithAModule, TimeBoxedTestCase):

    def test_while_the_module_is_asked_for_its_output_mode(self):
        module = self._module()
        module.hook = lambda name: '' if name == 'ROPT' else None
        mo = self._momonga(module)
        th, out = _in_thread(mo.open)
        _until(lambda: module.count('ROPT') == 1)

        mo.close()
        th.join(5)

        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        _until(lambda: module.connected == 0)

    def test_before_there_is_a_port(self):
        module = self._module()
        module.hook = lambda name: '' if name == 'ROPT' else None
        mo = self._momonga(module)
        real = serial.serial_for_url

        def after_a_close(*args, **kwargs):
            mo.close()
            return real(*args, **kwargs)

        with patch('serial.serial_for_url', after_a_close):
            th, out = _in_thread(mo.open)
            th.join(5)

        self.assertFalse(th.is_alive())
        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        _until(lambda: module.connected == 0)

    def test_just_before_the_reader_starts(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        unwanted = threading.Event()
        skw.should_stop = unwanted.is_set
        port = MagicMock(closed=False)
        with patch('serial.serial_for_url', return_value=port), \
             patch.object(skw, '_clear_buf'), \
             patch.object(skw, 'detect_device') as detect_device, \
             patch.object(skw, '_exec_ropt', lambda: unwanted.set() or skw.cancel_commands() or 1):
            with self.assertRaises(MomongaSkCommandCancelled):
                skw.open()
        detect_device.assert_not_called()
        port.close.assert_called_once_with()

    def test_while_the_meter_is_asked_for_its_unit(self):
        module = self._module()
        module.meter_silent = True
        mo = self._momonga(module)
        mo.recv_timeout = 30
        th, out = _in_thread(mo.open)
        _until(lambda: module.count('SKSENDTO') == 1)
        mo.close()
        th.join(5)
        self.assertIsInstance(out[0], MomongaSkCommandCancelled)
        _until(lambda: module.connected == 0)

    def test_an_interrupt_while_the_reader_is_waited_for(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        skw._ser = port = MagicMock(closed=False)
        skw._publisher_th = MagicMock(join=MagicMock(side_effect=KeyboardInterrupt))
        with self.assertRaises(KeyboardInterrupt):
            skw.close()
        port.close.assert_called_once_with()

    def test_from_two_threads_it_is_closed_once(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        skw._ser = port = MagicMock(closed=False)

        def close():
            time.sleep(0.05)
            port.closed = True

        port.close.side_effect = close
        threads = [_in_thread(skw.close)[0] for _ in range(4)]
        for th in threads:
            th.join(5)
        port.close.assert_called_once_with()

    def test_an_interrupt_during_the_goodbye_still_lets_it_go(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        receiver = mo.session_manager._receiver_th
        with patch.object(mo.session_manager.skw, 'skterm', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                mo.close()
        _until(lambda: module.connected == 0)
        receiver.join(5)
        self.assertFalse(receiver.is_alive())


class TestWhatOthersSeeWhileTheSessionIsRebuilt(_WithAModule, TimeBoxedTestCase):

    def _recovering(self, **kwargs):
        """A Momonga between two failed attempts, with the next far away."""
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0, 3600], **kwargs)
        mo.open()
        module.meter_silent, module.pan_found = True, False
        _in_thread(mo.get_instantaneous_power)
        _until(lambda: module.count('SKSCAN') == 2 and module.connected == 0)
        return module, mo

    def test_a_request_is_told_the_session_is_being_rebuilt(self):
        _, mo = self._recovering()
        mo.reopen_delays = None

        with self.assertRaisesRegex(MomongaNeedToReopen, 'in progress'):
            mo.get_instantaneous_power()

    def test_a_reader_waits_as_long_as_it_said_it_would(self):
        _, mo = self._recovering()

        started = time.monotonic()
        self.assertIsNone(mo.get_notification(timeout=0.3))
        self.assertGreaterEqual(time.monotonic() - started, 0.25)

    def test_a_rebuild_that_ends_while_one_looks_is_not_a_misuse(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo._life.rebuilders = 1

        class EndsNow:
            lost = False

            @property
            def rebuilders(self):
                mo.is_open = True
                return 0

        mo._life = EndsNow()
        with patch.object(mo, '_request_locked', lambda *_a: ['answer']):
            self.assertEqual(mo._request_to_get([]), ['answer'])
        mo.is_open = False
        self.assertIsNone(mo.get_notification(timeout=0))

    def test_nobody_reads_energy_before_its_unit_is_known(self):
        module = self._module()
        mo = self._momonga(module)
        seen = []
        real = mo._init_energy_unit

        def init():
            seen.append(mo.is_open)
            th, out = _in_thread(mo.get_measured_cumulative_energy)
            th.join(5)
            seen.append(type(out[0]))
            real()

        with patch.object(mo, '_init_energy_unit', init):
            mo.open()
        self.assertEqual(seen, [False, MomongaRuntimeError])
        self.assertTrue(mo.is_open)

    def test_a_reader_hears_that_the_rebuild_failed(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo._life.rebuilders = 1
        reader, out = _in_thread(lambda: mo.get_notification(timeout=10))
        time.sleep(0.05)
        self.assertTrue(reader.is_alive())
        with mo._changed:
            mo._life.lost, mo._life.rebuilders = True, 0
            mo._changed.notify_all()
        reader.join(5)
        self.assertIsInstance(out[0], MomongaNeedToReopen)

    def test_a_lost_session_stays_lost_until_it_is_opened_or_closed(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        module.pan_found = False
        for again in (mo.reopen, mo.open):
            with self.assertRaises(MomongaSkScanFailure):
                again()
            with self.assertRaises(MomongaNeedToReopen):
                mo.get_instantaneous_power()

        module.pan_found = True
        mo.open()
        self.assertFalse(mo._life.lost)
        self.assertEqual(mo.get_instantaneous_power(), 500)

        module.pan_found = False
        with self.assertRaises(MomongaSkScanFailure):
            mo.reopen()
        mo.close()
        with self.assertRaises(MomongaRuntimeError):
            mo.get_instantaneous_power()

    def test_a_session_nobody_rebuilds_is_lost_rather_than_never_opened(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0])
        mo.open()
        module.meter_silent, module.pan_found = True, False
        with self.assertRaises(MomongaNeedToReopen):
            mo.get_instantaneous_power()

        mo.reopen_delays = None
        for call in (mo.get_instantaneous_power, lambda: mo.get_notification(timeout=1)):
            with self.assertRaises(MomongaNeedToReopen):
                call()

    def test_a_momonga_never_opened_or_closed_is_still_a_misuse(self):
        module = self._module()
        mo = self._momonga(module, reopen_delays=[0])
        for _ in range(2):
            with self.assertRaises(MomongaRuntimeError):
                mo.get_instantaneous_power()
            with self.assertRaises(MomongaRuntimeError):
                mo.get_notification(timeout=0)
            mo.open()
            mo.close()


class TestTheSessionIsRebuiltOnlyOnce(_WithAModule, TimeBoxedTestCase):

    def test_two_reopens_at_once_build_one_session(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        joins = module.count('SKJOIN')
        held = threading.Event()

        def slowly(name):
            if name == 'SKSCAN':
                held.wait(5)

        module.hook = slowly
        first, first_out = _in_thread(mo.reopen)
        _until(lambda: module.count('SKSCAN') == 2)
        second, second_out = _waiting_its_turn(mo, mo.reopen)
        held.set()
        first.join(10)
        second.join(10)

        self.assertEqual((first_out, second_out), ([None], [None]))
        self.assertEqual(module.count('SKJOIN') - joins, 1)
        self.assertTrue(mo.is_open)

    def test_the_second_reopen_tries_for_itself_if_the_first_failed(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        held = threading.Event()
        module.pan_found = False

        def slowly(name):
            if name == 'SKSCAN' and module.count('SKSCAN') == 2:
                held.wait(5)

        module.hook = slowly
        first, first_out = _in_thread(mo.reopen)
        _until(lambda: module.count('SKSCAN') == 2)
        second, second_out = _waiting_its_turn(mo, mo.reopen)
        held.set()
        first.join(10)
        module.pan_found = True
        second.join(10)

        self.assertIsInstance(first_out[0], MomongaSkScanFailure)
        # whether it got in before the PAN was back does not matter here
        self.assertEqual(module.count('SKSCAN'), 3)
        self.assertEqual(len(second_out), 1)
        self.assertEqual(mo.is_open, second_out == [None])

    def test_a_request_refused_during_a_rebuild_leaves_the_new_session_alone(self):
        mo = Momonga('', '', '/dev/ttyUSB0', reopen_delays=[0])
        mo._life.rebuilders = 1     # another thread is at it
        rebuilt = []

        def it_finishes(_delay):
            mo.is_open = True
            mo._life.rebuilders = 0
            return False

        with patch.object(mo, '_closed_during', it_finishes), \
             patch.object(mo, 'reopen', lambda: rebuilt.append(1)), \
             patch.object(mo, '_request_locked', lambda *_a: ['answer']):
            self.assertEqual(mo._request_to_get([]), ['answer'])

        self.assertEqual(rebuilt, [])

    def test_opening_twice_does_not_leave_the_first_session_behind(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        mo.open()

        _until(lambda: module.connected == 1)
        self.assertEqual(module.count('SKTERM'), 1)
        self.assertEqual(mo.get_instantaneous_power(), 500)

    def test_to_the_others_opening_again_is_a_rebuild(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                module = self._module()
                mo = self._momonga(module)
                mo.open()
                if lost:
                    module.pan_found = False
                    with self.assertRaises(MomongaSkScanFailure):
                        mo.reopen()
                    module.pan_found = True
                scans, held = module.count('SKSCAN'), threading.Event()

                def slowly(name, held=held):
                    if name == 'SKSCAN':
                        held.wait(5)

                module.hook = slowly
                opener, opened = _in_thread(mo.open)
                _until(lambda: module.count('SKSCAN') > scans)

                with self.assertRaises(MomongaNeedToReopen):
                    mo.get_instantaneous_power()
                reader, out = _in_thread(lambda: mo.get_notification(timeout=10))
                reader.join(0.1)
                self.assertTrue(reader.is_alive())

                held.set()
                opener.join(10)
                self.assertEqual(opened, [mo])
                module.frame(AN_INF)
                reader.join(5)
                self.assertEqual(out[0]['properties'], {0xE7: 7})
                mo.close()

    def test_a_port_that_does_not_close_is_no_reason_not_to_open_again(self):
        module = self._module()
        mo = self._momonga(module)
        mo.open()
        close = mo.session_manager.close

        def failing():
            close()
            raise OSError(5, 'gone')

        with patch.object(mo.session_manager, 'close', failing):
            mo.open()
        self.assertEqual(mo.get_instantaneous_power(), 500)
        mo.close()


class TestAnOpeningThatFailsLeavesNothingOpen(_WithAModule, TimeBoxedTestCase):

    def test_the_first_open_is_not_retried_on_the_schedule(self):
        module = self._module()
        module.meter_silent = True
        mo = self._momonga(module, reopen_delays=[0, 0, 0])

        with self.assertRaises(MomongaNeedToReopen):
            mo.open()

        self.assertEqual(module.count('SKJOIN'), 1)
        _until(lambda: module.connected == 0)

    def test_an_interrupt_lets_the_port_go(self):
        module = self._module()
        mo = self._momonga(module)
        for where in ('_init_energy_unit', '_pause'):
            with self.subTest(where=where):
                with patch.object(Momonga, where, side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        mo.open()
                self.assertFalse(mo.is_open)
                _until(lambda: module.connected == 0)

    def test_an_interrupt_during_the_scan_lets_the_port_go(self):
        module = self._module()
        mo = self._momonga(module)
        with patch('momonga.momonga_sk_wrapper.MomongaSkWrapper.skscan',
                   side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                mo.open()
        _until(lambda: module.connected == 0)

    def test_a_failing_cleanup_does_not_hide_why(self):
        module = self._module()
        module.pan_found = False
        mo = self._momonga(module)
        with patch.object(mo.session_manager, 'close', side_effect=RuntimeError('and this too')):
            with self.assertRaises(MomongaSkScanFailure):
                mo.open()
        mo.session_manager.close()


    def test_nor_does_one_that_fails_after_the_session_was_up(self):
        mo = self._momonga(self._module())
        real = mo.session_manager.close
        with patch.object(mo, '_init_energy_unit', side_effect=MomongaNeedToReopen('why')), \
             patch.object(mo.session_manager, 'close', side_effect=RuntimeError('and this too')), \
             self.assertLogs('momonga.momonga', 'WARNING'):
            with self.assertRaises(MomongaNeedToReopen):
                mo.open()
        self.assertFalse(mo.is_open)
        real()

    def test_nor_does_a_port_that_will_not_close(self):
        mo = self._momonga(self._module())
        skw = mo.session_manager.skw
        real = skw.close
        with patch.object(skw, 'detect_device', side_effect=MomongaSkCommandCancelled('why')), \
             patch.object(skw, 'close', side_effect=RuntimeError('and this too')), \
             self.assertLogs('momonga.momonga_sk_wrapper', 'WARNING'):
            with self.assertRaises(MomongaSkCommandCancelled):
                skw.open()
        real()


class TestTheAsyncWrapper(_WithAModule, TimeBoxedAsyncTestCase):

    async def test_cancelling_the_way_in_closes_what_was_opened(self):
        module = self._module()
        held = threading.Event()
        self.addCleanup(held.set)

        def slowly(name):
            if name == 'SKSCAN':
                held.wait(2)

        module.hook = slowly
        amo = self._momonga(module, AsyncMomonga)

        async def use():
            async with amo:
                self.fail('it should not get this far')

        task = asyncio.create_task(use())
        while not module.count('SKSCAN'):
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(amo.is_open)
        for _ in range(500):
            if module.connected == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(module.connected, 0)

    async def test_an_opening_given_up_on_ends_before_a_worker_is_free(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0')
        opening, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        for _ in range(amo._close_executor._max_workers):
            amo._close_executor.submit(go_on.wait, 10)
        life = amo._sync._life
        with patch.object(amo._sync, 'open', lambda: (opening.set(), go_on.wait(10))):
            task = asyncio.create_task(amo.__aenter__())
            while not opening.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.1)
            self.assertTrue(life.over)
            go_on.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_a_close_that_fails_does_not_replace_the_cancellation(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0')
        opening = threading.Event()
        with patch.object(amo._sync, 'open', lambda: (opening.set(), time.sleep(0.2))), \
             patch.object(amo._sync, '_finish_closing', side_effect=RuntimeError('no')), \
             self.assertLogs('momonga.momonga_async', 'WARNING'):
            task = asyncio.create_task(amo.__aenter__())
            while not opening.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_what_was_still_queued_ends_with_the_rest(self):
        module = self._module()
        amo = self._momonga(module, AsyncMomonga, reopen_delays=[0.01] * 1000)
        async with amo:
            module.meter_silent, module.pan_found = True, False
            asked = [asyncio.ensure_future(amo.get_instantaneous_power()) for _ in range(12)]
            while module.count('SKSCAN') < 3:
                await asyncio.sleep(0.01)
        scans = module.count('SKSCAN')
        module.meter_silent, module.pan_found = False, True
        results = await asyncio.wait_for(asyncio.gather(*asked, return_exceptions=True), 10)
        self.assertTrue(all(isinstance(r, momonga.MomongaError) for r in results), results)
        self.assertEqual(module.count('SKSCAN'), scans)
        await self._is_closed_for_good(module, amo)

    async def test_an_open_asked_for_before_the_close_does_not_come_after_it(self):
        module = self._module()
        amo = self._momonga(module, AsyncMomonga)
        go_on = threading.Event()
        self.addCleanup(go_on.set)
        busy = [amo._run(go_on.wait, 5, executor=amo._life_executor) for _ in range(2)]
        late = asyncio.ensure_future(amo.open())
        await asyncio.sleep(0.05)
        await amo.close()
        go_on.set()
        await asyncio.gather(*busy)
        with self.assertRaises(MomongaSkCommandCancelled):
            await late
        self.assertEqual(module.commands, [])
        self.assertIs(await amo.open(), amo)
        await amo.close()

    async def test_a_cancelled_close_says_so_and_still_closes(self):
        self.enterContext(self.assertNoLogs('asyncio'))
        # a machine that is slow for a moment is not what this is about
        asyncio.get_running_loop().slow_callback_duration = 60
        complaints = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, c: complaints.append(c))
        for error in (None, OSError('unplugged')):
            with self.subTest(error=error):
                amo = AsyncMomonga('', '', '/dev/ttyUSB0', max_workers=1)
                going, go_on, done = threading.Event(), threading.Event(), threading.Event()

                def close(_close, going=going, go_on=go_on, done=done, error=error):
                    going.set()
                    go_on.wait(5)
                    done.set()
                    if error:
                        raise error

                amo._sync._finish_closing = close
                task = asyncio.create_task(amo.close())
                while not going.is_set():
                    await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(done.is_set())
                with (self.assertLogs if error else self.assertNoLogs)('momonga.momonga_async') as logs:
                    go_on.set()
                    while not done.is_set():
                        await asyncio.sleep(0.01)
                    await asyncio.sleep(0.05)
                if error:
                    self.assertIn('unplugged', logs.output[0])
                for pool in (amo._executor, amo._notif_executor, amo._life_executor, amo._close_executor):
                    pool.shutdown(wait=False)
                del task
                gc.collect()
        self.assertEqual(complaints, [])

    async def test_a_failure_after_the_loop_has_ended_is_logged_too(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0', max_workers=1)
        going, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def close(_close):
            going.set()
            go_on.wait(5)
            raise OSError('unplugged')

        async def interrupted():
            task = asyncio.create_task(amo.close())
            while not going.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.wait([task])

        amo._sync._finish_closing = close
        th, _ = _in_thread(lambda: asyncio.run(interrupted()))
        while th.is_alive():
            await asyncio.sleep(0.01)
        with self.assertNoLogs('concurrent.futures'), self.assertLogs('momonga.momonga_async') as logs:
            go_on.set()
            amo._close_executor.shutdown()
        self.assertIn('unplugged', logs.output[0])

    async def test_closes_nobody_waits_for_do_not_end_what_is_opened_next(self):
        module = self._module()
        amo = self._momonga(module, AsyncMomonga)
        await amo.open()
        module.hook = lambda name: '' if name == 'SKTERM' else None
        with patch('momonga.momonga_session_manager._SKTERM_LIMIT', 1):
            for _ in range(amo._close_executor._max_workers + 1):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(amo.close(), 0.1)
            await amo.open()
        module.hook = None
        await asyncio.sleep(0.3)
        self.assertTrue(amo.is_open)
        self.assertIsInstance(await amo.get_instantaneous_power(), int)
        await amo.close()

    async def _abandon_two_reopens(self, module, amo):
        module.hook = lambda name: '' if name == 'SKSCAN' else None
        for _ in range(2):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(amo.reopen(), 0.3)

    async def _is_closed_for_good(self, module, amo):
        module.hook = None
        for _ in range(500):
            if module.connected == 0:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        self.assertEqual(module.connected, 0)
        self.assertFalse(amo.is_open)

    async def test_leaving_closes_though_every_lifecycle_worker_is_taken(self):
        module = self._module()
        amo = self._momonga(module, AsyncMomonga)
        started = None
        async with amo:
            await self._abandon_two_reopens(module, amo)
            started = time.monotonic()
        self.assertLess(time.monotonic() - started, 5)
        await self._is_closed_for_good(module, amo)

    async def test_leaving_by_cancellation_closes_too(self):
        module = self._module()
        amo = self._momonga(module, AsyncMomonga)
        said, inside = threading.Event(), asyncio.Event()
        self.addCleanup(said.set)

        async def use():
            async with amo:
                await self._abandon_two_reopens(module, amo)
                inside.set()

        task = asyncio.create_task(use())
        await inside.wait()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self._is_closed_for_good(module, amo)

    async def test_open_returns_the_instance_like_the_other_one(self):
        amo = self._momonga(self._module(), AsyncMomonga)
        self.assertIs(await amo.open(), amo)
        await amo.close()

    async def test_no_workers_at_all_is_refused_as_a_bad_value(self):
        for count in (0, -1):
            with self.assertRaises(MomongaValueError):
                AsyncMomonga('', '', '/dev/ttyUSB0', max_workers=count)


class TestWhereTheKeyIsNotThere(_WithAModule, TimeBoxedTestCase):
    """What SKSENDTO is asked to do without a key is the caller's to choose."""

    def _secs(self, **kwargs):
        module = self._module()
        self._momonga(module, **kwargs).open()
        return {line.split()[4] for line in module.lines if line.startswith('SKSENDTO')}

    def test_it_stays_as_it_was_unless_asked(self):
        self.assertEqual(self._secs(), {'2'})

    def test_it_can_be_told_never_to_send_in_the_clear(self):
        self.assertEqual(self._secs(require_encryption=True), {'1'})

    def test_it_survives_a_reopen(self):
        module = self._module()
        mo = self._momonga(module, require_encryption=True)
        mo.open()
        mo.reopen()
        self.assertEqual({line.split()[4] for line in module.lines
                          if line.startswith('SKSENDTO')}, {'1'})

    def test_the_async_one_passes_it_on(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0', require_encryption=True)
        self.assertEqual(amo._sync.session_manager.skw.sksendto_sec, 1)

    def test_it_is_given_by_name_only(self):
        # the two classes differ in what comes after reopen_delays
        for cls, before in ((Momonga, (3, 3)), (AsyncMomonga, (None, 3, 3))):
            with self.subTest(cls=cls.__name__), self.assertRaises(TypeError):
                cls('', '', '/dev/ttyUSB0', 115200, True, None, *before, True)


if __name__ == '__main__':
    unittest.main()
