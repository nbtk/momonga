"""
An INFC is answered when it arrives.

Tied to get_notification() the answer went out whenever somebody got round to
reading, and never if nobody did, and the meter asks again meanwhile.

Run:
  python -m unittest tests/test_infc_reply_unit.py -v
"""
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from momonga.momonga import Momonga
from momonga.momonga_echonet_enum import ECHONET_LITE_PORT
from momonga.momonga_exception import MomongaNeedToReopen
from momonga.momonga_response import SkParsedRxUdp
from tests._timebox import TimeBoxedTestCase

CONTROLLER = b'\x05\xff\x01'
POWER = b'\x01\xe7\x04\x00\x00\x03\xe8'


METER = b'\x02\x88\x01'


def _infc(deoj=CONTROLLER, properties=POWER, ehd=b'\x10\x81', seoj=METER):
    data = ehd + b'\x12\x34' + seoj + deoj + b'\x74' + properties
    return SkParsedRxUdp(src_addr='FE80::1', dst_addr='', src_port=ECHONET_LITE_PORT,
                         dst_port=ECHONET_LITE_PORT, src_mac=b'', side=0, sec=1, data=data)


class _AReceivingMomonga(TimeBoxedTestCase):

    def setUp(self):
        self.mo = Momonga('', '', '/dev/ttyUSB0')
        self.mo.is_open = True
        self.sm = self.mo.session_manager = MagicMock()
        self.sm.notif_q = queue.Queue()
        self.sent = queue.Queue()
        self.sm.xmitter = lambda payload, timeout=None: self.sent.put(payload)

    def _answer_to(self, frame):
        self.mo._route_meter_frame(frame)
        for th in threading.enumerate():
            if th.name == 'momonga-infc-res':
                self.assertTrue(th.daemon)      # it must not keep a program from ending
                th.join(5)
        try:
            return self.sent.get_nowait()
        except queue.Empty:
            return None


class TestTheReply(_AReceivingMomonga):

    def test_it_goes_out_with_nobody_reading(self):
        self.assertEqual(self._answer_to(_infc()),
                         b'\x10\x81\x12\x34\x05\xff\x01\x02\x88\x01\x7a\x01\xe7\x00')

    def test_reading_it_does_not_send_another(self):
        self._answer_to(_infc())
        self.assertIn(0xE7, self.mo.get_notification(timeout=1)['properties'])
        self.assertTrue(self.sent.empty())

    def test_a_notification_is_delivered_whatever_became_of_the_reply(self):
        for error in (MomongaNeedToReopen('gone'), OSError('unplugged'), RuntimeError('a bug')):
            with self.subTest(error=type(error).__name__):
                self.sm.xmitter = MagicMock(side_effect=error)
                with self.assertLogs('momonga.momonga', 'WARNING'):
                    self._answer_to(_infc())
                self.assertIn(0xE7, self.mo.get_notification(timeout=1)['properties'])

    def test_what_cannot_be_answered_is_not(self):
        for what, frame in (('cut short', _infc(properties=b'\x01\xe7\x04\x00')),
                            ('more than it counts', _infc(properties=POWER + b'\xe8\x00')),
                            ('no properties at all', _infc(properties=b''))):
            with self.subTest(what), self.assertLogs('momonga.momonga', 'WARNING'):
                self.assertIsNone(self._answer_to(frame))

    def test_a_frame_of_another_format_is_neither_answered_nor_passed_on(self):
        self.assertIsNone(self._answer_to(_infc(ehd=b'\x10\x82')))
        self.assertTrue(self.sm.notif_q.empty())

    def test_the_receiver_does_not_wait_for_it_to_go_out(self):
        held = threading.Event()
        self.addCleanup(held.set)
        self.sm.xmitter = lambda payload, timeout=None: held.wait(10)
        started = time.monotonic()
        self.mo._route_meter_frame(_infc())
        self.assertLess(time.monotonic() - started, 1)


class TestWhatAsksForNoReply(_AReceivingMomonga):

    def test_it_gets_none(self):
        answer = bytearray(_infc().data)
        for esv in (0x73, 0x72, 0x71, 0x7E):        # INF, and answers to requests
            with self.subTest(esv=hex(esv)):
                answer[10] = esv
                self.assertIsNone(self._answer_to(SimpleNamespace(data=bytes(answer), lqi=0, rssi=0)))
        with self.subTest('an INFC of something else'):
            self.assertIsNone(self._answer_to(_infc(seoj=b'\x01\x30\x01')))


if __name__ == '__main__':
    unittest.main()
