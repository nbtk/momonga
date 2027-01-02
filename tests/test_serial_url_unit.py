"""
Opening a device by its path and by a pyserial URL.

The far end here is a stand-in that answers ROPT and SKINFO in the words
BP35C2 uses. pyserial is not mocked: the bytes cross a real TCP
connection, and a real pseudo-terminal for the local path, because the two
are different classes inside pyserial and only opening them shows that both
do what the wrapper asks of a port.

Run:
  python -m unittest tests/test_serial_url_unit.py -v
"""
import contextlib
import os
import queue
import socket
import threading
import unittest
from unittest.mock import MagicMock

import serial

from momonga.momonga_device import BP35C2Strategy, parse_sk_line
from momonga.momonga_exception import MomongaIOError, MomongaNeedToReopen
from momonga.momonga_sk_wrapper import PUBLISHER_STOPPED, MomongaSkWrapper
from tests._timebox import TimeBoxedTestCase

ANSWERS = {
    b'ROPT': b'OK 01\r\n',
    b'SKINFO': b'EINFO FE80:0000:0000:0000:0200:00FF:FE00:0001'
               b' 020000FFFE000001 21 FFFF 0 \r\nOK\r\n',
}

ERXUDP = (b'ERXUDP FE80:0000:0000:0000:0200:00FF:FE00:0002'
          b' FE80:0000:0000:0000:0200:00FF:FE00:0001 0E1A 0E1A'
          b' 020000FFFE000002 50 1 0 000F 1081000102880105FF017201E10101\r\n')


def _answer_commands(read, write):
    """Be the module until the port is closed."""
    pending = b''
    while True:
        try:
            chunk = read(256)
        except OSError:  # what a pseudo-terminal gives instead of b''
            return
        if not chunk:
            return
        *lines, pending = (pending + chunk).split(b'\r')
        for line in lines:
            write(ANSWERS.get(line.strip(), b''))


class TestOpeningByUrlAndByPath(TimeBoxedTestCase):

    def _tcp_module(self):
        """A module behind a TCP bridge. Gives back its URL and a function
        returning the accepted connection."""
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        accepted = queue.Queue()

        def serve():
            conn, _peer = listener.accept()
            with conn:
                accepted.put(conn)
                _answer_commands(conn.recv, conn.sendall)

        threading.Thread(target=serve, daemon=True).start()
        return ('socket://127.0.0.1:%d' % listener.getsockname()[1],
                lambda: accepted.get(timeout=5))

    def _assert_a_frame_arrives(self, skw, send):
        lines = queue.Queue()
        skw.subscribers['test'] = lines
        send(ERXUDP)

        frame = parse_sk_line(lines.get(timeout=5), skw.device_strategy)

        self.assertEqual(frame.data, bytes.fromhex('1081000102880105FF017201E10101'))
        self.assertEqual(frame.lqi, 0x50)

    def test_a_socket_url_reaches_the_module(self):
        url, connection = self._tcp_module()

        with contextlib.closing(MomongaSkWrapper(url).open()) as skw:
            self.assertIsInstance(skw.device_strategy, BP35C2Strategy)
            self._assert_a_frame_arrives(skw, connection().sendall)

    @unittest.skipUnless(hasattr(os, 'openpty'), 'needs a pseudo-terminal')
    def test_a_local_path_reaches_the_module(self):
        module_end, device_end = os.openpty()
        self.addCleanup(os.close, module_end)
        module = threading.Thread(target=_answer_commands, daemon=True, args=(
            lambda size: os.read(module_end, size),
            lambda data: os.write(module_end, data)))
        module.start()
        # the thread's read returns once nothing holds the device end open
        self.addCleanup(module.join, 5)
        self.addCleanup(os.close, device_end)

        with contextlib.closing(MomongaSkWrapper(os.ttyname(device_end)).open()) as skw:
            self.assertIsInstance(skw.device_strategy, BP35C2Strategy)
            self._assert_a_frame_arrives(skw, lambda data: os.write(module_end, data))

    def test_a_connection_that_drops_asks_for_a_reopen(self):
        url, connection = self._tcp_module()

        with contextlib.closing(MomongaSkWrapper(url).open()) as skw:
            lines = queue.Queue()
            skw.subscribers['test'] = lines
            connection().shutdown(socket.SHUT_RDWR)
            self.assertIs(lines.get(timeout=5), PUBLISHER_STOPPED)

            with self.assertRaises(MomongaNeedToReopen):
                skw.skinfo()


class TestAUrlThatCannotBeOpened(TimeBoxedTestCase):

    def _assert_refused(self, url):
        with self.assertRaises(MomongaIOError) as caught:
            MomongaSkWrapper(url).open()
        self.assertIn(url, str(caught.exception))
        return caught.exception.__cause__

    def test_a_scheme_pyserial_does_not_know(self):
        # the one pyserial reports with ValueError rather than SerialException
        self.assertIsInstance(self._assert_refused('nosuch://127.0.0.1:7000'),
                              ValueError)

    def test_a_socket_url_without_a_usable_port(self):
        for url in ('socket://127.0.0.1', 'socket://127.0.0.1:serial',
                    'socket://127.0.0.1:65536'):
            with self.subTest(url=url):
                self.assertIsInstance(self._assert_refused(url),
                                      serial.SerialException)

    def test_a_host_that_is_not_listening(self):
        with socket.create_server(('127.0.0.1', 0)) as listener:
            port = listener.getsockname()[1]

        self._assert_refused('socket://127.0.0.1:%d' % port)

    def test_value_error_outside_open_is_not_wrapped(self):
        skw = MomongaSkWrapper('/dev/ttyUSB0')
        skw._ser = MagicMock()
        skw._ser.readline.side_effect = ValueError('unexpected caller value error')

        with self.assertRaises(ValueError) as caught:
            skw._readline()

        self.assertNotIsInstance(caught.exception, MomongaIOError)


if __name__ == '__main__':
    unittest.main()
