"""
A history is the one that was asked for, or an error.

Which day or time a history covers is set by one request and read by another.
Somebody else's choice can land in between, and the answer says which one it
is, so the two are compared as the specification asks (3.3.2, 3.3.3, 3.3.5).

Run:
  python -m unittest tests/test_history_choice_unit.py -v
"""
import datetime
import threading
import time
import unittest

from momonga.momonga import Momonga
from momonga.momonga_echonet_data import (EchonetDataParser as Parser,
                                          EchonetPropertyWithData, now_in_japan)
from momonga.momonga_echonet_enum import EchonetPropertyCode as EPC
from momonga.momonga_exception import MomongaResponseNotExpected
from tests._timebox import TimeBoxedTestCase

NOON = datetime.datetime(2026, 8, 29, 12, 0)
NOON_EDT = b'\x07\xea\x08\x1d\x0c\x00'
OTHER_EDT = b'\x07\xea\x08\x1c\x0c\x00'
ONE_POINT = b'\x01' + b'\x00\x00\x00\x01' * 2
NOT_SET = b'\xff' * 6


class _AMeterWithOneChoice(TimeBoxedTestCase):

    def setUp(self):
        self.mo = mo = Momonga('', '', '/dev/ttyUSB0')
        mo.is_open = True
        mo.energy_unit = mo.energy_coefficient = 1
        self.chosen = 0xFF
        self.leading = None
        mo._request_to_set = self._set
        mo._request_to_get = self._get

    def _set(self, reqs):
        for r in reqs:
            if r.epc == EPC.day_for_historical_data_1:
                self.chosen = r.edt[0]
        time.sleep(0.02)

    def _get(self, reqs):
        epc = reqs[0].epc
        if epc in (EPC.historical_cumulative_energy_1,
                   EPC.historical_cumulative_energy_1_reversed):
            edt = bytes([0, self.chosen]) + b'\x00\x00\x00\x01' * 48
        else:
            edt = self.leading + ONE_POINT
        return [EchonetPropertyWithData(epc, edt)]


class TestTheAnswerIsCompared(_AMeterWithOneChoice):

    def test_the_day_asked_for(self):
        got = self.mo.get_historical_cumulative_energy_1(day=3)
        self.assertEqual(got[0]['timestamp'].date(),
                         now_in_japan().date() - datetime.timedelta(days=3))

    def test_another_day(self):
        self.mo._request_to_set = lambda _reqs: None    # the choice does not stick
        self.chosen = 5
        for reverse in (False, True):
            with self.subTest(reverse=reverse), \
                    self.assertRaises(MomongaResponseNotExpected) as caught:
                self.mo.get_historical_cumulative_energy_1(day=3, reverse=reverse)
            self.assertIn('0005', str(caught.exception))

    def test_the_time_asked_for_and_another(self):
        for read in (self.mo.get_historical_cumulative_energy_2,
                     self.mo.get_historical_cumulative_energy_3):
            with self.subTest(read=read.__name__):
                self.leading = NOON_EDT
                self.assertEqual(read(NOON, 1)[0]['timestamp'], NOON)
                self.leading = OTHER_EDT
                with self.assertRaises(MomongaResponseNotExpected):
                    read(NOON, 1)


class TestThreadsDoNotTradeDays(_AMeterWithOneChoice):

    def test_everybody_gets_the_day_they_asked_for(self):
        wrong = []

        def read(day):
            for _ in range(5):
                try:
                    got = self.mo.get_historical_cumulative_energy_1(day=day)
                except MomongaResponseNotExpected as e:
                    wrong.append(e)
                    continue
                if got[0]['timestamp'].date() != (now_in_japan().date()
                                                  - datetime.timedelta(days=day)):
                    wrong.append(day)

        def choose():
            for _ in range(10):
                self.mo.set_day_for_historical_data_1(40)
                self.mo.request_to_set(day_for_historical_data_1={'day': 41})

        threads = [threading.Thread(target=read, args=(d,), daemon=True) for d in (1, 2, 3)]
        threads.append(threading.Thread(target=choose, daemon=True))
        for th in threads:
            th.start()
        for th in threads:
            th.join(20)
        self.assertEqual(wrong, [])


class TestFewerPointsThanAskedFor(_AMeterWithOneChoice):

    def test_they_are_still_of_the_time_asked_for(self):
        self.leading = NOON_EDT
        self.assertEqual(len(self.mo.get_historical_cumulative_energy_2(NOON, 3)), 1)
        self.assertEqual(len(self.mo.get_historical_cumulative_energy_3(NOON, 3)), 1)


class TestNobodyChoosesWhileAnotherReads(_AMeterWithOneChoice):

    def _wait_for_each_other(self, read, choose):
        reading, go_on, chosen = threading.Event(), threading.Event(), threading.Event()
        real = self._get

        def get(reqs):
            reading.set()
            go_on.wait(5)
            return real(reqs)

        self.mo._request_to_get = get
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        self.assertTrue(reading.wait(5))
        threading.Thread(target=lambda: (choose(), chosen.set()), daemon=True).start()
        in_between = chosen.wait(0.2)
        go_on.set()
        reader.join(5)
        self.assertFalse(in_between)
        self.assertTrue(chosen.wait(5))

    def test_it_waits_until_the_history_has_been_read(self):
        mo, self.leading = self.mo, NOON_EDT
        reads = {1: lambda: mo.get_historical_cumulative_energy_1(1),
                 2: lambda: mo.get_historical_cumulative_energy_2(NOON, 1),
                 3: lambda: mo.get_historical_cumulative_energy_3(NOON, 1)}
        chooses = {'day': lambda: mo.set_day_for_historical_data_1(4),
                   'several': lambda: mo.request_to_set(day_for_historical_data_1={'day': 4}),
                   'time 2': lambda: mo.set_time_for_historical_data_2(NOON, 1),
                   'time 3': lambda: mo.set_time_for_historical_data_3(NOON, 1)}
        for history, read in reads.items():
            for what, choose in chooses.items():
                with self.subTest(history=history, choosing=what):
                    self._wait_for_each_other(read, choose)


class TestNothingHasBeenChosenYet(TimeBoxedTestCase):
    """The values the meter starts out with, appendix release R 3.3.25."""

    def test_the_day(self):
        self.assertIsNone(Parser.parse_day_for_historical_data_1(b'\xff'))
        self.assertEqual(Parser.parse_day_for_historical_data_1(b'\x00'), 0)
        self.assertEqual(Parser.parse_day_for_historical_data_1(b'\x63'), 99)

    def test_the_history_of_no_day(self):
        got = Parser.parse_historical_cumulative_energy_1(
            b'\x00\xff' + b'\xff\xff\xff\xfe' * 48, 1, 1)
        self.assertEqual(len(got), 48)
        self.assertEqual({(p['timestamp'], p['cumulative energy']) for p in got}, {(None, None)})

    def test_the_histories_of_no_time(self):
        for parse in (Parser.parse_historical_cumulative_energy_2,
                      Parser.parse_historical_cumulative_energy_3):
            with self.subTest(parse=parse.__name__):
                got = parse(NOT_SET + b'\x01' + b'\xff\xff\xff\xfe' * 2, 1, 1)
                self.assertEqual([p['timestamp'] for p in got], [None])

    def test_the_times(self):
        for parse in (Parser.parse_time_for_historical_data_2,
                      Parser.parse_time_for_historical_data_3):
            self.assertEqual(parse(NOT_SET + b'\x01'),
                             {'timestamp': None, 'number of data points': 1})


if __name__ == '__main__':
    unittest.main()
