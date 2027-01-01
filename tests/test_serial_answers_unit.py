"""
What the port hands over is not always a whole line, or a sane one.

Run:
  python -m unittest tests/test_serial_answers_unit.py -v
"""
import unittest
from unittest.mock import MagicMock, patch

from momonga.momonga_device import BP35C2Strategy, parse_sk_line
from momonga.momonga_exception import (MomongaIOError, MomongaSkCommandUnsupported,
                                       MomongaSkResponseNotExpected)
from momonga.momonga_response import SkScanResponse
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

    def test_a_line_that_lost_its_last_byte_is_still_one(self):
        skw = _wrapper(b'OK\r', b'\n', b'EVENT 25\r\n')
        self.assertEqual([skw._readline() for _ in range(3)], ['OK', '', 'EVENT 25'])

    def test_a_stray_start_gives_way_to_a_line_that_starts_afresh(self):
        for line in (b'EVENT 33 x\r\n', b'ERXUDP x\r\n', b'OK\r\n', b'FAIL ER04\r\n'):
            with self.subTest(line=line):
                skw = _wrapper(b'EVENT 2', line)
                with self.assertLogs('momonga.momonga_sk_wrapper', 'WARNING'):
                    skw._readline()
                    self.assertEqual(skw._readline(), line.decode().strip())


class TestLinesNobodyIsWaitingFor(TimeBoxedTestCase):

    def test_they_are_kept_only_up_to_a_point(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        q = skw.subscribers['cmd_exec_q']
        with patch('momonga.momonga_sk_wrapper._IDLE_LINES_LIMIT', 5):
            for i in range(20):
                skw._drop_idle_lines()
                q.put(i)
        self.assertEqual([q.get_nowait() for _ in range(q.qsize())], [15, 16, 17, 18, 19])

    def test_the_publisher_sees_to_it(self):
        skw = _wrapper(*[b'EVENT 21\r\n'] * 20)
        with patch('momonga.momonga_sk_wrapper._IDLE_LINES_LIMIT', 5):
            skw.received_packet_publisher()     # ends when the mock runs out
        self.assertLessEqual(skw.subscribers['cmd_exec_q'].qsize(), 6)


class TestCredentialsStayOutOfTheLog(TimeBoxedTestCase):

    def test_also_where_the_echo_no_longer_names_its_command(self):
        skw = _wrapper(b'SKSETWD C SECRETPASS12\r\n', b'x 00112233445566778899AABBCCDDEEFF\r\n')
        with patch.object(skw, 'exec_command'):
            skw.sksetpwd('SECRETPASS12')
            skw.sksetrbid('00112233445566778899AABBCCDDEEFF')
        with self.assertLogs('momonga.momonga_sk_wrapper', 'DEBUG') as logs:
            skw._readline()
            skw._readline()
        text = ' '.join(logs.output)
        self.assertNotIn('SECRETPASS12', text)
        self.assertNotIn('00112233445566778899AABBCCDDEEFF', text)
        self.assertEqual(text.count('****'), 2)


    def test_the_end_of_the_id_that_a_scan_prints(self):
        skw = _wrapper(b'  PairID:CCDDEEFF\r\n')
        with self.assertLogs('momonga.momonga_sk_wrapper', 'DEBUG') as logs:
            self.assertEqual(skw._readline().strip(), 'PairID:CCDDEEFF')
        self.assertNotIn('CCDDEEFF', ' '.join(logs.output))

    def test_also_as_bytes_are_written_in_python(self):
        skw = _wrapper(b'x AB\\CD\r\n')
        with patch.object(skw, 'exec_command'):
            skw.sksetpwd('AB\\CD')
        self.assertEqual(skw._mask("could not read b'x AB\\\\CD'"), "could not read b'x ****'")


class TestWhatWasSentLast(TimeBoxedTestCase):
    """An EVENT 21 is about this, and nothing else says what it is about."""

    def test_it_is_the_last_datagram_whatever_came_after(self):
        skw = _wrapper()
        for payload in (b'one', b'two'):
            skw.subscribers['cmd_exec_q'] = MagicMock(empty=lambda: True, get=lambda **_k: 'OK')
            skw.exec_command(['SKSENDTO'], payload=payload)
            skw.exec_command(['SKINFO'])
            self.assertEqual(skw.last_payload, payload)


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


class TestANumberBeyondAllMeasure(TimeBoxedTestCase):

    def test_it_makes_the_line_unreadable_and_no_more(self):
        huge = 'F' * 300
        line = ('ERXUDP FE80::1 FE80::2 0E1A 0E1A 020000FFFE000002 %s 1 0 0001 00' % huge)
        self.assertIsNone(parse_sk_line(line, BP35C2Strategy()))
        res = ['EVENT 20 FE80::1 0', 'EPANDESC', '  Channel:21', '  Channel Page:01', '  Pan ID:8888',
               '  Addr:00112233445566AA', '  LQI:' + huge, '  Side:0', '  PairID:12345678', 'EVENT 22 FE80::1 0']
        with self.assertRaises(MomongaSkResponseNotExpected):
            SkScanResponse(res, BP35C2Strategy().decode_scan_side)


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
