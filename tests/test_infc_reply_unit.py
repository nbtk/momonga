"""
An INFC is answered when it arrives, by whoever it was addressed to.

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
from unittest.mock import MagicMock, patch

from momonga.momonga import _INFC_LIMIT, Momonga
from momonga.momonga_device import BP35C2Strategy
from momonga.momonga_echonet_enum import ECHONET_LITE_PORT
from momonga.momonga_exception import MomongaNeedToReopen
from momonga.momonga_response import SkParsedRxUdp
from momonga.momonga_session_manager import _STOP_RECEIVER, MomongaSessionManager
from tests._timebox import TimeBoxedTestCase

CONTROLLER, ANY_CONTROLLER = b'\x05\xff\x01', b'\x05\xff\x00'
NODE, OTHER = b'\x0e\xf0\x01', b'\x05\xff\x02'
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
        for _ in range(500):            # until the thread that answers has gone
            if not self.mo._infc_answering:
                break
            time.sleep(0.01)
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
                self.assertFalse(self.mo._infc_answering)

    def test_it_comes_from_whom_it_was_addressed_to(self):
        for deoj, seoj in ((ANY_CONTROLLER, CONTROLLER), (NODE, NODE),
                           (b'\x0e\xf0\x00', NODE)):
            with self.subTest(deoj=deoj.hex()):
                self.assertEqual(self._answer_to(_infc(deoj))[4:7], seoj)

    def test_the_node_itself_is_answered_but_its_news_is_not_the_meters(self):
        answer = self._answer_to(_infc(NODE, b'\x01\xd5\x04\x01\x02\x88\x01', seoj=NODE))
        self.assertEqual(answer[4:10], NODE + NODE)
        self.assertTrue(self.sm.notif_q.empty())

    def test_what_cannot_be_answered_is_not(self):
        for what, frame in (('somebody else', _infc(OTHER)),
                            ('cut short', _infc(properties=b'\x01\xe7\x04\x00')),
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


class TestManyAtOnce(_AReceivingMomonga):

    @staticmethod
    def _answering_threads():
        return {th for th in threading.enumerate() if th.name == 'momonga-infc-res'}

    def test_one_thread_answers_them_and_gives_up_the_oldest(self):
        held, sending = threading.Event(), threading.Event()
        self.addCleanup(held.set)
        answered = []

        def xmitter(payload, timeout=None):
            sending.set()
            held.wait(10)
            answered.append((payload[2:4], timeout))

        self.sm.xmitter = xmitter
        before = self._answering_threads()
        self.mo._route_meter_frame(_infc())
        self.assertTrue(sending.wait(5))
        with self.assertLogs('momonga.momonga', 'WARNING') as logs:
            for _ in range(_INFC_LIMIT + 3):
                self.mo._route_meter_frame(_infc())
        answering, = self._answering_threads() - before
        self.assertTrue(answering.daemon)       # it must not keep a program from ending
        self.assertEqual(len(logs.output), 3)

        held.set()
        for _ in range(500):
            if not self.mo._infc_answering:
                break
            time.sleep(0.01)
        self.assertEqual(len(answered), 1 + _INFC_LIMIT)
        self.assertTrue(all(0 < timeout <= 15 for _, timeout in answered))

    def test_the_next_one_finds_a_thread_again(self):
        for _ in range(3):
            self.assertIsNotNone(self._answer_to(_infc()))
            time.sleep(0.02)

    def test_notifications_nobody_reads_do_not_pile_up_for_ever(self):
        with patch('momonga.momonga._NOTIFICATION_LIMIT', 5), \
             self.assertLogs('momonga.momonga', 'WARNING') as logs:
            for i in range(7):
                self.mo._route_meter_frame(_infc(properties=b'\x01\xe7\x04' + i.to_bytes(4, 'big')))
        self.assertEqual(len(logs.output), 1)       # not one for each, for months on end
        self.assertEqual([self.mo.get_notification(timeout=0)['properties'][0xE7]
                          for _ in range(5)], [2, 3, 4, 5, 6])

    def test_it_is_said_again_once_somebody_had_been_reading(self):
        with patch('momonga.momonga._NOTIFICATION_LIMIT', 2), \
             self.assertLogs('momonga.momonga', 'WARNING') as logs:
            for _ in range(4):
                self.mo._route_meter_frame(_infc())
            self.mo.get_notification(timeout=0)
            for _ in range(4):
                self.mo._route_meter_frame(_infc())
        self.assertEqual(len(logs.output), 2)


class TestWhatTheModuleSaysOfTheReply(TimeBoxedTestCase):
    """EVENT 21 does not say which datagram it is about, and a request took the
    failure of a reply for its own: it paused and sent itself again."""

    def _published(self, last_payload):
        sm = MomongaSessionManager('', '', '/dev/ttyUSB0')
        sm.skw = MagicMock()
        sm.skw.device_strategy = BP35C2Strategy()
        sm.skw.last_payload = last_payload
        sm._pkt_sbsc_q.put('EVENT 21 FE80:0000:0000:0000:0000:0000:0000:0001 0 01')
        sm._pkt_sbsc_q.put(_STOP_RECEIVER)
        sm._receiver()
        return sm.recv_q.qsize()

    def test_it_is_not_passed_to_a_request(self):
        header = b'\x10\x81\x00\x01' + CONTROLLER + METER
        self.assertEqual(self._published(header + b'\x7a' + b'\x01\xe7\x00'), 0)
        self.assertEqual(self._published(header + b'\x62' + b'\x01\xe7\x00'), 1)
        self.assertEqual(self._published(None), 1)


if __name__ == '__main__':
    unittest.main()
