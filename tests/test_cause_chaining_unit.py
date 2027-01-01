"""
Why the background thread stopped, reachable from the exception.

A publisher or receiver that dies records what killed it, and the
MomongaNeedToReopen raised afterwards put that in its message and nowhere
else - so the reason a dongle was pulled could be read by a person and not by
a program. It is the __cause__ now, which is where an unplugged dongle is
distinguishable from a module that stopped answering.

Run:
  python -m unittest tests/test_cause_chaining_unit.py -v
"""
import socket
import unittest
from unittest.mock import MagicMock, patch

import serial

import momonga
from momonga.momonga_exception import MomongaIOError, MomongaNeedToReopen
from momonga.momonga_session_manager import MomongaSessionManager
from momonga.momonga_sk_wrapper import MomongaSkWrapper
from tests._fake_module import FakeModule, without_the_wait_for_a_real_port
from tests._timebox import TimeBoxedTestCase


class TestAPublisherThatDiedSaysWhy(TimeBoxedTestCase):

    @staticmethod
    def _wrapper_with(cause):
        skw = MomongaSkWrapper('/dev/ttyUSB0', 115200)
        skw._ser = MagicMock()
        skw.publisher_exception = cause
        return skw

    def test_the_cause_is_the_recorded_exception_itself(self):
        cause = MomongaIOError('could not read from /dev/ttyUSB0')

        with self.assertRaises(MomongaNeedToReopen) as caught:
            self._wrapper_with(cause)._raise_if_publisher_died()

        self.assertIs(caught.exception.__cause__, cause)

    def test_an_unplugged_dongle_stays_recognisable(self):
        # the whole point: a program can tell this from a meter going quiet
        cause = MomongaIOError('device disconnected')

        with self.assertRaises(MomongaNeedToReopen) as caught:
            self._wrapper_with(cause)._raise_if_publisher_died()

        self.assertIsInstance(caught.exception.__cause__, MomongaIOError)

    def test_something_that_is_not_a_momonga_error_is_carried_too(self):
        cause = serial.SerialException('device disconnected')

        with self.assertRaises(MomongaNeedToReopen) as caught:
            self._wrapper_with(cause)._raise_if_publisher_died()

        self.assertIs(caught.exception.__cause__, cause)

    def test_a_healthy_publisher_raises_nothing(self):
        self._wrapper_with(None)._raise_if_publisher_died()  # must not raise


class TestAReceiverThatDiedSaysWhy(TimeBoxedTestCase):

    @staticmethod
    def _manager_with(cause):
        sm = MomongaSessionManager('', '', '/dev/ttyUSB0')
        sm.receiver_exception = cause
        return sm

    def test_the_cause_is_the_recorded_exception_itself(self):
        cause = RuntimeError('receiver died')

        with self.assertRaises(MomongaNeedToReopen) as caught:
            self._manager_with(cause).raise_if_receiver_died()

        self.assertIs(caught.exception.__cause__, cause)

    def test_a_healthy_receiver_raises_nothing(self):
        self._manager_with(None).raise_if_receiver_died()  # must not raise


class TestTheMessageStillCarriesIt(TimeBoxedTestCase):
    """Chaining is for programs; the message is what ends up in a log line, so
    it keeps naming the cause too."""

    def test_the_publisher_message_names_the_type_and_text(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0', 115200)
        skw._ser = MagicMock()
        skw.publisher_exception = MomongaIOError('device disconnected')

        with self.assertRaises(MomongaNeedToReopen) as caught:
            skw._raise_if_publisher_died()

        self.assertIn('MomongaIOError', str(caught.exception))
        self.assertIn('device disconnected', str(caught.exception))


class TestThroughTheWholeStack(TimeBoxedTestCase):

    @staticmethod
    def _causes(error):
        while error is not None:
            yield error
            error = error.__cause__

    def test_an_unplugged_dongle_is_found_behind_a_failed_request(self):
        with without_the_wait_for_a_real_port():
            module = FakeModule()
            self.addCleanup(module.stop)
            mo = momonga.Momonga('', '', module.url)
            self.addCleanup(mo.close)
            mo.internal_xmit_interval = 0
            mo.open()
            module._conn.shutdown(socket.SHUT_RDWR)
            mo.session_manager._receiver_th.join(5)
            with self.assertRaises(MomongaNeedToReopen) as caught:
                mo.get_instantaneous_power()
        self.assertTrue(any(isinstance(e, MomongaIOError) for e in self._causes(caught.exception)),
                        list(self._causes(caught.exception)))
        self.assertIn('MomongaIOError', str(caught.exception))

    def test_what_a_recovery_failed_of_is_the_cause(self):
        mo = momonga.Momonga('', '', '/dev/ttyUSB0', reopen_delays=[0])
        failure = momonga.MomongaSkScanFailure('no PAN')
        with patch.object(mo, '_request', side_effect=MomongaNeedToReopen('lost')), \
             patch.object(mo, 'reopen', side_effect=failure), \
             self.assertRaises(MomongaNeedToReopen) as caught:
            mo.get_instantaneous_power()
        self.assertIs(caught.exception.__cause__, failure)


if __name__ == '__main__':
    unittest.main()
