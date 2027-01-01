"""
Who decides whether there is a session: the caller, and the last word wins.

A request that recovers on its own, a reopen() from another thread and the
close() that ends it all used to act on the session without regard to each
other, so a closed Momonga could come back by itself and keep the port.

Run:
  python -m unittest tests/test_session_ownership_unit.py -v
"""
import asyncio
import itertools
import threading
import time
import unittest
from unittest.mock import patch

import momonga
from momonga import AsyncMomonga, Momonga
from momonga.momonga_exception import (MomongaNeedToReopen, MomongaRuntimeError,
                                       MomongaSkCommandCancelled,
                                       MomongaSkScanFailure, MomongaValueError)
from tests._fake_module import FakeModule, without_the_wait_for_a_real_port
from tests._timebox import TimeBoxedAsyncTestCase, TimeBoxedTestCase


def _until(condition, seconds=10):
    give_up = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > give_up:
            raise AssertionError('it never came to that')
        time.sleep(0.01)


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
        _until(lambda: not mo._reopen_done.is_set())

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
            mo._close_requested.set()

        with patch.object(mo.session_manager, 'open', open_then_close):
            with self.assertRaises(MomongaSkCommandCancelled):
                mo.open()
        self.assertEqual(module.count('SKSENDTO'), 0)
        self.assertFalse(mo.is_open)
        _until(lambda: module.connected == 0)

    def test_after_the_last_question_of_the_opening(self):
        module = self._module()
        mo = self._momonga(module)
        with patch.object(mo, '_init_energy_unit', mo._close_requested.set):
            with self.assertRaises(MomongaSkCommandCancelled):
                mo.open()
        _until(lambda: module.connected == 0)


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

        with self.assertRaises(MomongaNeedToReopen):
            mo.get_instantaneous_power()

    def test_a_reader_waits_as_long_as_it_said_it_would(self):
        _, mo = self._recovering()

        started = time.monotonic()
        self.assertIsNone(mo.get_notification(timeout=0.3))
        self.assertGreaterEqual(time.monotonic() - started, 0.25)

    def test_a_reader_hears_that_the_rebuild_failed(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        mo._reopen_done.clear()
        reader, out = _in_thread(lambda: mo.get_notification(timeout=10))
        time.sleep(0.05)
        self.assertTrue(reader.is_alive())
        mo._session_lost = True
        mo._reopen_done.set()
        reader.join(5)
        self.assertIsInstance(out[0], MomongaNeedToReopen)

    def test_opening_or_closing_by_hand_settles_a_lost_session(self):
        for settle in ('open', 'close'):
            with self.subTest(settle=settle):
                module = self._module()
                mo = self._momonga(module)
                mo.open()
                module.pan_found = False
                with self.assertRaises(MomongaSkScanFailure):
                    mo.reopen()
                with self.assertRaises(MomongaNeedToReopen):
                    mo.get_instantaneous_power()

                if settle == 'close':
                    mo.close()
                else:
                    with self.assertRaises(MomongaSkScanFailure):
                        mo.open()

                with self.assertRaises(MomongaRuntimeError) as caught:
                    mo.get_instantaneous_power()
                self.assertNotIsInstance(caught.exception, MomongaNeedToReopen)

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
        second, second_out = _in_thread(mo.reopen)
        time.sleep(0.1)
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
        second, second_out = _in_thread(mo.reopen)
        time.sleep(0.1)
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
        mo._reopen_done.clear()     # another thread is at it
        rebuilt = []

        def it_finishes(_delay):
            mo.is_open = True
            mo._reopen_done.set()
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
        for where in ('_init_energy_unit', '_raise_if_close_requested'):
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

    async def test_a_close_that_fails_does_not_replace_the_cancellation(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0')
        opening = threading.Event()
        with patch.object(amo._sync, 'open', lambda: (opening.set(), time.sleep(0.2))), \
             patch.object(amo._sync, 'close', side_effect=RuntimeError('no')), \
             self.assertLogs('momonga.momonga_async', 'WARNING'):
            task = asyncio.create_task(amo.__aenter__())
            while not opening.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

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
        self.assertEqual(self._secs(sksendto_sec=1), {'1'})

    def test_it_survives_a_reopen(self):
        module = self._module()
        mo = self._momonga(module, sksendto_sec=1)
        mo.open()
        mo.reopen()
        self.assertEqual({line.split()[4] for line in module.lines
                          if line.startswith('SKSENDTO')}, {'1'})

    def test_the_async_one_passes_it_on(self):
        amo = AsyncMomonga('', '', '/dev/ttyUSB0', sksendto_sec=1)
        self.assertEqual(amo._sync.session_manager.skw.sksendto_sec, 1)

    def test_anything_else_is_refused(self):
        for sec in (0, 3, -1):
            with self.subTest(sec=sec), self.assertRaises(momonga.MomongaValueError):
                Momonga('', '', '/dev/ttyUSB0', sksendto_sec=sec)


if __name__ == '__main__':
    unittest.main()
