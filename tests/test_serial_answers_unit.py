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

    def test_an_unfinished_one_does_not_spoil_a_much_later_one(self):
        skw = _wrapper(b'ERXU', b'OK\r\n')
        with patch('momonga.momonga_sk_wrapper.time.monotonic', return_value=100.0):
            skw._readline()
        with patch('momonga.momonga_sk_wrapper.time.monotonic', return_value=200.0), \
             self.assertLogs('momonga.momonga_sk_wrapper', 'WARNING'):
            self.assertEqual(skw._readline(), 'OK')


class TestTheOptionCommands(TimeBoxedTestCase):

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
