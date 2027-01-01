"""
How long an answer is waited for, and what the next attempt looks like.

The application interface specification gives the meter 20 seconds for one
property and 60 for several or for a history (table 2-5), and does not let a
request be sent again under the transaction id that timed out (2.4.3).

Run:
  python -m unittest tests/test_response_timer_unit.py -v
"""
import dataclasses
import math
import threading
import time
import unittest

from momonga.momonga import Momonga
from momonga.momonga_echonet_data import EchonetProperty
from momonga.momonga_echonet_enum import EchonetPropertyCode as EPC
from momonga.momonga_exception import (MomongaNeedToReopen, MomongaResponseNotExpected,
                                       MomongaValueError)
from tests.test_request_loop_unit import (NEIGHBOR_DISCOVERY, POWER, SENT, TX_DONE,
                                          _AModuleThatReportsItsSends, _event, _reply)
from tests._timebox import TimeBoxedTestCase


class TestTheSpecifiedTimers(TimeBoxedTestCase):

    def setUp(self):
        self.mo = Momonga('', '', '/dev/ttyUSB0')

    def _timer(self, *epcs):
        return self.mo._response_timeout([EchonetProperty(epc) for epc in epcs])

    def test_one_property(self):
        self.assertEqual(self._timer(EPC.instantaneous_power), 20)

    def test_several_properties(self):
        self.assertEqual(self._timer(EPC.instantaneous_power, EPC.instantaneous_current), 60)

    def test_a_history_whatever_the_number(self):
        for epc in (0xE2, 0xE4, 0xEC, 0xEE):
            with self.subTest(epc=hex(epc)):
                self.assertEqual(self._timer(EPC(epc)), 60)

    def test_a_number_of_ones_own_is_taken_as_it_is(self):
        self.mo.recv_timeout = 5
        self.assertEqual(self._timer(EPC.historical_cumulative_energy_1), 5)
        self.mo.recv_timeout = None
        self.assertEqual(self._timer(EPC.instantaneous_power), 20)


class TestWhatTheManualGivesAsDefaults(TimeBoxedTestCase):

    def test_they_are_the_defaults(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        self.assertEqual((mo.xmit_retries, mo.recv_timeout, mo.xmit_timeout,
                          mo.internal_xmit_interval), (12, None, 300, 5))


class TestValuesThatCannotWork(TimeBoxedTestCase):

    def test_they_are_refused_when_set(self):
        mo = Momonga('', '', '/dev/ttyUSB0')
        for name, bad in (('recv_timeout', 0), ('recv_timeout', -1),
                          ('recv_timeout', math.inf), ('recv_timeout', math.nan),
                          ('xmit_timeout', math.inf), ('xmit_timeout', math.nan),
                          ('internal_xmit_interval', -1), ('internal_xmit_interval', math.inf),
                          ('xmit_retries', 0), ('xmit_retries', -1)):
            with self.subTest(name=name, value=bad):
                before = getattr(mo, name)
                with self.assertRaises(MomongaValueError):
                    setattr(mo, name, bad)
                self.assertEqual(getattr(mo, name), before)


class TestTheNextAttempt(_AModuleThatReportsItsSends):

    def test_a_timeout_is_followed_by_a_new_transaction_id(self):
        self.script = [[_event(TX_DONE, SENT)], [_event(TX_DONE, SENT)], ['reply']]
        self.assertEqual(self.mo.get_instantaneous_power(), POWER)
        self.assertEqual(len(set(self.attempts)), 3)

    def test_a_late_answer_to_an_earlier_attempt_counts(self):
        real = self.sm.xmitter

        def xmitter(payload, timeout=None):
            real(payload, timeout)
            if len(self.attempts) == 2:
                self.sm.recv_q.put(_reply(self.attempts[0]))

        self.sm.xmitter = xmitter
        self.script = [[]]
        self.assertEqual(self.mo.get_instantaneous_power(), POWER)
        self.assertEqual(len(self.attempts), 2)

    def test_events_do_not_push_the_deadline_back(self):
        self.mo.xmit_retries = 1
        self.script = [[]]
        stop = threading.Event()
        self.addCleanup(stop.set)

        def chatter():
            while not stop.wait(0.05):
                self.sm.recv_q.put(_event(NEIGHBOR_DISCOVERY))

        threading.Thread(target=chatter, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(MomongaNeedToReopen):
            self.mo.get_instantaneous_power()
        self.assertLess(time.monotonic() - started, 2)   # recv_timeout is 0.2

    def test_asking_for_nothing_sends_nothing(self):
        self.script = [['reply']]
        self.assertEqual(self.mo.request_to_get(set()), {})
        self.assertEqual(self.attempts, [])


class TestAnAnswerThatCouldNotBeUsed(_AModuleThatReportsItsSends):
    """It is waited past, but not in silence: a meter all of whose answers fail
    the same check would look like one that does not answer."""

    def _given_up_on(self, **changes):
        answer = dataclasses.replace(_reply(b'\x00\x01'), **changes)
        self.mo.xmit_retries, self.mo._transaction_id = 1, 0
        self.script = [[answer]]
        with self.assertLogs('momonga.momonga', 'WARNING') as logs, \
             self.assertRaises(MomongaNeedToReopen) as caught:
            self.mo.get_instantaneous_power()
        self.assertIsInstance(caught.exception.__cause__, MomongaResponseNotExpected)
        reason = str(caught.exception.__cause__)
        self.assertIn(reason, str(caught.exception))
        self.assertIn(reason, ' '.join(logs.output))
        return reason

    def test_the_reason_is_told(self):
        whole = _reply(b'\x00\x01').data
        for changes, reason in (({'data': whole + b'\x00'}, 'wrong length'),
                                ({'data': whole[:2] + b'\x77\x77' + whole[4:]}, 'transaction'),
                                ({'dst_port': 716}, 'port 716'),
                                ({'side': 1}, 'HAN'),
                                ({'src_addr': 'FE80::2'}, 'smart meter')):
            with self.subTest(reason=reason):
                self.assertIn(reason, self._given_up_on(**changes))

    def test_silence_has_no_reason(self):
        self.mo.xmit_retries, self.script = 1, [[]]
        with self.assertRaises(MomongaNeedToReopen) as caught:
            self.mo.get_instantaneous_power()
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn('ignored', str(caught.exception))


class TestTheTransactionIdHasTwoBytes(_AModuleThatReportsItsSends):

    def test_it_starts_over(self):
        self.mo._transaction_id = 0xFFFE
        self.script = [['reply']]
        for _ in range(3):
            self.assertEqual(self.mo.get_instantaneous_power(), POWER)
        self.assertEqual(self.attempts, [b'\xff\xff', b'\x00\x00', b'\x00\x01'])
        self.assertEqual(self.mo._transaction_id, 1)


if __name__ == '__main__':
    unittest.main()
