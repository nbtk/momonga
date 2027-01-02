"""
What the port hands over is not always a whole line, or a sane one.

Run:
  python -m unittest tests/test_serial_answers_unit.py -v
"""
import unittest
from unittest.mock import MagicMock, patch

from momonga.momonga_exception import (MomongaIOError, MomongaSkCommandUnsupported,
                                       MomongaSkResponseNotExpected)
from momonga.momonga_sk_wrapper import MomongaSkWrapper
from tests._timebox import TimeBoxedTestCase


def _wrapper(*answers):
    skw = MomongaSkWrapper('/dev/ttyUSB0')
    skw._ser = MagicMock()
    skw._ser.readline.side_effect = list(answers)
    skw._ser.read.side_effect = list(answers)
    skw._ser.read_until.side_effect = list(answers)
    return skw


class TestALineInPieces(TimeBoxedTestCase):

    def test_it_is_handed_over_whole(self):
        skw = _wrapper(b'O', b'', b'K\r\n', b'EVENT 25\r\n')
        self.assertEqual([skw._readline() for _ in range(4)], ['', '', 'OK', 'EVENT 25'])

    def test_a_line_that_lost_its_last_byte_is_still_one(self):
        skw = _wrapper(b'OK\r', b'\n', b'EVENT 25\r\n')
        self.assertEqual([skw._readline() for _ in range(3)], ['OK', '', 'EVENT 25'])


class TestCredentialsStayOutOfTheLog(TimeBoxedTestCase):

    def test_the_end_of_the_id_that_a_scan_prints(self):
        skw = _wrapper(b'  PairID:CCDDEEFF\r\n')
        with self.assertLogs('momonga.momonga_sk_wrapper', 'DEBUG') as logs:
            self.assertEqual(skw._readline().strip(), 'PairID:CCDDEEFF')
        self.assertNotIn('CCDDEEFF', ' '.join(logs.output))


class TestTheOptionCommands(TimeBoxedTestCase):

    def test_an_answer_after_the_echo(self):
        for answer in (b'OK 01\r', b'ROPT\rOK 01\r', b'ROPT\r\nOK 01\r'):
            with self.subTest(answer=answer):
                skw = _wrapper(*(bytes([b]) for b in answer))
                self.assertEqual(skw._exec_ropt(), 1)

    def _asked(self, call, answer):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        skw._ser = MagicMock()
        rest = [bytes([b]) for b in answer]
        skw._ser.read.side_effect = lambda *_a: rest.pop(0) if rest else b''
        skw._ser.readline.side_effect = lambda *_a: b''
        skw._ser.read_until.side_effect = lambda *_a, **_k: (
            answer if rest and not rest.clear() else b'')
        return call(skw)

    def test_an_ropt_answer_that_is_not_a_number(self):
        for answer in (b'OK zz\r', b'OK \xff\xfe\r'):
            with self.subTest(answer=answer), self.assertRaises(MomongaSkResponseNotExpected):
                self._asked(lambda skw: skw._exec_ropt(), answer)

    def test_a_wopt_that_is_refused_says_so_at_once(self):
        with self.assertRaises(MomongaSkCommandUnsupported):
            self._asked(lambda skw: skw._exec_wopt(1), b'FAIL ER04\r')

    def test_a_wopt_the_module_does_not_have_is_not_taken_for_an_ropt(self):
        # it would go on in binary, and fail minutes later for no visible reason
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        with patch('serial.serial_for_url', return_value=MagicMock()), \
             patch.object(skw, '_clear_buf'), \
             patch.object(skw, '_exec_ropt', return_value=0), \
             patch.object(skw, '_exec_wopt', side_effect=MomongaSkCommandUnsupported('WOPT')):
            with self.assertRaises(MomongaSkCommandUnsupported):
                skw.open()


class TestOpeningAgain(TimeBoxedTestCase):

    def test_it_starts_without_half_a_line_of_last_time(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        skw._partial_line = b'ERXU'
        with patch('serial.serial_for_url', return_value=MagicMock()), \
             patch.object(skw, '_clear_buf'), \
             patch.object(skw, '_exec_ropt', return_value=1), \
             patch.object(skw, 'received_packet_publisher'), \
             patch.object(skw, 'detect_device'):
            skw.open()
        self.assertEqual(skw._partial_line, b'')


class TestAPortThatIsGone(TimeBoxedTestCase):

    def test_what_flush_raises_is_a_momonga_error_too(self):
        try:
            import termios
        except ImportError:
            self.skipTest('only where there is a termios')
        skw = _wrapper()
        skw._ser.flush.side_effect = termios.error(5, 'Input/output error')
        skw._ser.write.side_effect = None
        with self.assertRaises(MomongaIOError):
            skw._writeline('SKVER')


if __name__ == '__main__':
    unittest.main()
