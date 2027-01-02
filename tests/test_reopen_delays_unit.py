import time
import unittest
from unittest.mock import patch

import momonga
from tests._timebox import TimeBoxedTestCase


class TestReopenDelays(TimeBoxedTestCase):
    def setUp(self) -> None:
        self.instance = momonga.Momonga('rbid', 'pwd', '/dev/null', reopen_delays=[256.0, 1024.0])

    def test_request_retries_after_reopen(self) -> None:
        request_calls = []

        def fake_request(_esv, _props):
            request_calls.append(1)
            if len(request_calls) == 1:
                raise momonga.MomongaNeedToReopen('retry me')
            return ['ok']

        with patch.object(self.instance, '_request', side_effect=fake_request), \
                patch.object(self.instance, 'reopen') as reopen_mock, \
                patch.object(self.instance, '_closed_during', return_value=False) as sleep_mock, \
                self.assertLogs(momonga.logger, 'WARNING') as logged:
            result = self.instance._request_with_recovery(
                momonga.momonga.EchonetServiceCode.get,
                [],
            )

        self.assertEqual(result, ['ok'])
        self.assertEqual(len(request_calls), 2)
        reopen_mock.assert_called_once_with()
        sleep_mock.assert_called_once_with(256.0)
        self.assertIn('MomongaNeedToReopen: retry me', logged.output[0])

    def test_request_raises_after_delays_exhausted(self) -> None:
        with patch.object(self.instance, '_request', side_effect=momonga.MomongaNeedToReopen('still failing')), \
                patch.object(self.instance, 'reopen') as reopen_mock, \
                patch.object(self.instance, '_closed_during', return_value=False) as sleep_mock:
            with self.assertRaises(momonga.MomongaNeedToReopen):
                self.instance._request_with_recovery(
                    momonga.momonga.EchonetServiceCode.get,
                    [],
                )

        self.assertEqual(reopen_mock.call_count, 2)
        self.assertEqual(sleep_mock.call_args_list[0].args, (256.0,))
        self.assertEqual(sleep_mock.call_args_list[1].args, (1024.0,))

    def test_negative_delay_is_rejected(self) -> None:
        instance = momonga.Momonga('rbid', 'pwd', '/dev/null', reopen_delays=[-1.0])

        with patch.object(instance, '_request', side_effect=momonga.MomongaNeedToReopen('retry me')):
            with self.assertRaises(momonga.MomongaValueError):
                instance._request_with_recovery(
                    momonga.momonga.EchonetServiceCode.get,
                    [],
                )


class TestTheDelayIsWaitedOut(TimeBoxedTestCase):
    """The tests above stand in for the wait, so this is the only one that would
    see it come back at once - a reconnect with no back-off at all."""

    def _timed(self, delay):
        mo = momonga.Momonga('', '', '/dev/ttyUSB0')
        started = time.monotonic()
        with mo._until_closed():
            closed = mo._closed_during(delay)
        return closed, time.monotonic() - started

    def test_in_full(self):
        for delay in (0.2, 1.3):        # within one slice, and over more than one
            with self.subTest(delay=delay):
                closed, took = self._timed(delay)
                self.assertFalse(closed)
                self.assertGreaterEqual(took, delay - 0.01)

    def test_the_session_that_failed_again_is_replaced_too(self):
        mo = momonga.Momonga('', '', '/dev/ttyUSB0', reopen_delays=[0, 0, 0])
        mo.is_open = True
        built = []

        def reopen():
            mo.session_manager = object()
            built.append(mo.session_manager)

        with patch.object(mo, '_request', side_effect=momonga.MomongaNeedToReopen('lost')), \
             patch.object(mo, 'reopen', reopen):
            with self.assertRaises(momonga.MomongaNeedToReopen):
                mo._request_to_get([])
        self.assertEqual(len(built), 3)

    def test_none_at_all(self):
        self.assertLess(self._timed(0)[1], 0.5)

    def test_between_the_attempts_of_a_recovery(self):
        mo = momonga.Momonga('', '', '/dev/ttyUSB0', reopen_delays=[0.1, 0.2])
        at = []
        with patch.object(mo, '_request', side_effect=momonga.MomongaNeedToReopen('lost')), \
             patch.object(mo, '_reopen_once', lambda _failed: at.append(time.monotonic())):
            started = time.monotonic()
            with self.assertRaises(momonga.MomongaNeedToReopen):
                mo._request_to_get([])
        self.assertGreaterEqual(at[0] - started, 0.09)
        self.assertGreaterEqual(at[1] - at[0], 0.19)


if __name__ == '__main__':
    unittest.main()
