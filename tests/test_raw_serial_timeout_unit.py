"""
Unit tests for the raw serial reads open() performs before the publisher starts.

Run:
  python -m unittest tests/test_raw_serial_timeout_unit.py -v
"""
import unittest
from unittest.mock import MagicMock, patch

from momonga.momonga_exception import MomongaTimeoutError
from momonga.momonga_sk_wrapper import _PUBLISHER_READ_TIMEOUT, MomongaSkWrapper
from tests._timebox import TimeBoxedTestCase

ROPT = '_exec_ropt'
WOPT = '_exec_wopt'


def _make_skw():
    skw = MomongaSkWrapper('/dev/ttyUSB0', 115200)
    skw._ser = MagicMock()
    return skw


class TestSerialPortTimeout(TimeBoxedTestCase):

    def test_open_gives_the_port_a_finite_timeout(self):
        # __clear_buf() restores whatever the port was created with
        skw = MomongaSkWrapper('/dev/ttyUSB0')

        with patch('momonga.momonga_sk_wrapper.serial.Serial') as serial_cls:
            with patch.object(skw, ROPT, return_value=1), \
                 patch.object(skw, '_clear_buf'), \
                 patch.object(skw, 'received_packet_publisher'), \
                 patch.object(skw, 'detect_device'):
                skw.open()
            skw.close()

        timeout = serial_cls.call_args.kwargs.get('timeout')
        self.assertIsNotNone(timeout)
        self.assertGreater(timeout, 0)

    def test_clear_buf_restores_the_finite_timeout(self):
        skw = _make_skw()
        skw._ser.timeout = 300
        skw._ser.read.return_value = b''

        skw._clear_buf()

        self.assertEqual(skw._ser.timeout, 300)


class _CountingPort:
    """Remembers every timeout it is given."""

    def __init__(self):
        self.assigned = []

    @property
    def timeout(self):
        return self.assigned[-1] if self.assigned else 300

    @timeout.setter
    def timeout(self, value):
        self.assigned.append(value)

    closed = False

    def readline(self):
        return b'OK\r\n'

    def close(self):
        self.closed = True


class TestThePublisherReadsUnderATimeoutSetOnce(TimeBoxedTestCase):
    """Assigning the timeout is not free on every port. pyserial's rfc2217://
    renegotiates the whole port setup with the far end each time, and doing it
    twice a line cost 0.4 s a command. Nothing else reads the port once the
    publisher runs, so there is nobody to give the old value back to."""

    def test_open_sets_it_before_the_publisher_starts(self):
        port = _CountingPort()
        seen = []
        skw = MomongaSkWrapper('/dev/ttyUSB0')

        with patch('momonga.momonga_sk_wrapper.serial.serial_for_url', return_value=port), \
             patch.object(skw, ROPT, return_value=1), \
             patch.object(skw, '_clear_buf'), \
             patch.object(skw, 'received_packet_publisher',
                          side_effect=lambda: seen.append(port.timeout)), \
             patch.object(skw, 'detect_device'):
            skw.open()
            skw.close()

        self.assertEqual(seen, [_PUBLISHER_READ_TIMEOUT])

    def test_reading_a_line_leaves_the_timeout_alone(self):
        skw = _make_skw()
        skw._ser = port = _CountingPort()

        for _ in range(3):
            self.assertEqual(skw._readline(), 'OK')

        self.assertEqual(port.assigned, [])


class TestRawReadGuards(TimeBoxedTestCase):

    def test_ropt_reports_a_silent_module(self):
        skw = _make_skw()
        skw._ser.read.return_value = b''  # what read() returns once the timeout expires

        with self.assertRaises(MomongaTimeoutError):
            skw._exec_ropt()

    def test_wopt_reports_a_silent_module(self):
        skw = _make_skw()
        skw._ser.read.return_value = b''

        with self.assertRaises(MomongaTimeoutError):
            skw._exec_wopt(1)


if __name__ == '__main__':
    unittest.main()
