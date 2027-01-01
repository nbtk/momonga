"""
An argument that cannot be meant is refused where it is given, and one that can
only be meant one way is taken that way.

Run:
  python -m unittest tests/test_wrong_arguments_unit.py -v
"""
import datetime
import time
import os
import unittest
from unittest.mock import MagicMock, patch

from momonga.momonga import Momonga
from momonga.momonga_async import AsyncMomonga
from momonga.momonga_echonet_data import (EchonetDataBuilder, EchonetDataParser,
                                          EchonetPropertyWithData, now_in_japan)
from momonga.momonga_echonet_enum import EchonetPropertyCode as EPC
from momonga.momonga_exception import (MomongaResponseNotExpected, MomongaRuntimeError,
                                       MomongaValueError)
from momonga.momonga_session_manager import MomongaSessionManager
from tests._timebox import TimeBoxedTestCase

JST = datetime.timezone(datetime.timedelta(hours=9))


class TestTheConstructor(TimeBoxedTestCase):

    def test_credentials_that_were_never_set(self):
        # what os.environ.get() gives for a variable that is not there
        for cls in (Momonga, AsyncMomonga):
            for args in ((None, 'secret', 'dev'), ('secret', None, 'dev'), ('secret', 'secret', None),
                         (b'secret', 'secret', 'dev')):
                with self.subTest(cls=cls.__name__, args=args):
                    with self.assertRaises(MomongaValueError) as caught:
                        cls(*args)
                    self.assertNotIn('secret', str(caught.exception))

    def test_a_count_that_is_not_one(self):
        for name in ('scan_retries', 'join_retries'):
            for value in (0, 2.5, None, '3'):
                with self.subTest(name=name, value=value), self.assertRaises(MomongaValueError):
                    Momonga('', '', 'dev', **{name: value})
        for value in (0, 2.5, None):
            with self.subTest(max_workers=value), self.assertRaises(MomongaValueError):
                AsyncMomonga('', '', 'dev', max_workers=value)
            with self.subTest(xmit_retries=value), self.assertRaises(MomongaValueError):
                Momonga('', '', 'dev').xmit_retries = value

    def test_reset_dev_may_be_any_truth(self):
        for value in (True, 1, False, 0):
            with self.subTest(value=value):
                sm = MomongaSessionManager('', '', 'dev', reset_dev=value)
                sm.skw = MagicMock(subscribers={})
                sm.open()
                sm.close()
                self.assertEqual(sm.skw.skreset.called, bool(value))


class TestTheDirection(TimeBoxedTestCase):

    def test_reverse_may_be_any_truth(self):
        normal = {'get_measured_cumulative_energy': EPC.measured_cumulative_energy,
                  'get_historical_cumulative_energy_1': EPC.historical_cumulative_energy_1,
                  'get_cumulative_energy_measured_at_fixed_time':
                      EPC.cumulative_energy_measured_at_fixed_time}
        for name, epc in normal.items():
            for reverse in (False, 0, None, True, 1):
                with self.subTest(name=name, reverse=reverse):
                    mo, asked = Momonga('', '', 'dev'), []
                    mo._request_to_set = lambda _reqs: None
                    mo._request_to_get = lambda reqs, asked=asked: (
                        asked.append(reqs[0].epc) or [EchonetPropertyWithData(reqs[0].epc, None)])
                    mo._parse_or_wrap = lambda *_a: None
                    getattr(mo, name)(reverse=reverse)
                    self.assertEqual(asked[0] == epc, not reverse)


class TestACodeWithoutAParser(TimeBoxedTestCase):

    def test_nothing_is_sent_for_it(self):
        mo = Momonga('', '', 'dev')
        mo._request_to_get = MagicMock()
        for code in (0xD5, 0x1FF, 'E7'):
            with self.subTest(code=code):
                with self.assertRaises(MomongaRuntimeError) as caught:
                    mo.request_to_get({EPC.instantaneous_power, code})
                self.assertIn(code if isinstance(code, str) else '%X' % code, str(caught.exception))
        mo._request_to_get.assert_not_called()


    def test_codes_that_can_be_gone_through_only_once(self):
        mo = Momonga('', '', 'dev')
        mo._request_to_get = lambda reqs: [EchonetPropertyWithData(r.epc, b'\x30') for r in reqs]
        self.assertEqual(mo.request_to_get(epc for epc in [EPC.operation_status]),
                         {EPC.operation_status: True})


@unittest.skipUnless(hasattr(time, 'tzset'), 'needs tzset')
class TestTheMeterIsInJapan(TimeBoxedTestCase):
    """A container is usually on UTC, which is yesterday until nine."""

    def setUp(self):
        before = os.environ.get('TZ')

        def restore():
            os.environ.pop('TZ', None)
            if before is not None:
                os.environ['TZ'] = before
            time.tzset()

        self.addCleanup(restore)

    def _everywhere(self):
        for tz in ('UTC', 'Asia/Tokyo', 'America/Los_Angeles'):
            os.environ['TZ'] = tz
            time.tzset()
            with self.subTest(tz=tz):
                yield

    def test_now_is_the_time_there(self):
        for _ in self._everywhere():
            there = datetime.datetime.now(JST).replace(tzinfo=None)
            self.assertLess(abs(now_in_japan() - there), datetime.timedelta(seconds=5))
            self.assertIsNone(now_in_japan().tzinfo)

    def test_the_histories_are_asked_from_then(self):
        for series in (2, 3):
            for _ in self._everywhere():
                mo, asked = Momonga('', '', 'dev'), []
                setattr(mo, 'set_time_for_historical_data_%d' % series,
                        lambda timestamp, _n, asked=asked: asked.append(timestamp))
                mo._request_to_get = lambda reqs: [EchonetPropertyWithData(reqs[0].epc, None)]
                with self.assertRaises(MomongaResponseNotExpected):
                    getattr(mo, 'get_historical_cumulative_energy_%d' % series)()
                there = datetime.datetime.now(JST).replace(tzinfo=None)
                self.assertLess(abs(asked[0] - there), datetime.timedelta(seconds=5))

    def test_the_ends_of_the_calendar(self):
        utc = datetime.timezone.utc
        for build in (EchonetDataBuilder.build_edata_to_set_time_for_historical_data_2,
                      EchonetDataBuilder.build_edata_to_set_time_for_historical_data_3):
            with self.assertRaises(MomongaValueError):
                build(datetime.datetime(9999, 12, 31, 23, 0, tzinfo=utc), 1)

    def test_today_is_the_day_there(self):
        early = datetime.datetime(2027, 1, 1, 3, 10)
        edt = b'\x00\x01' + b'\x00\x00\x00\x01' * 48
        with patch('momonga.momonga_echonet_data.now_in_japan', return_value=early):
            got = EchonetDataParser.parse_historical_cumulative_energy_1(edt, 1, 1)
        self.assertEqual(got[0]['timestamp'], datetime.datetime(2026, 12, 31))

    def test_a_time_that_says_where_it_is_from_is_converted(self):
        for build in (EchonetDataBuilder.build_edata_to_set_time_for_historical_data_2,
                      EchonetDataBuilder.build_edata_to_set_time_for_historical_data_3):
            expected = build(datetime.datetime(2027, 1, 1, 3, 0), 1)
            for _ in self._everywhere():
                self.assertEqual(build(datetime.datetime(2027, 1, 1, 3, 0, tzinfo=JST), 1), expected)
                self.assertEqual(build(datetime.datetime(2026, 12, 31, 18, 0,
                                                         tzinfo=datetime.timezone.utc), 1), expected)
                self.assertEqual(build(datetime.datetime(2027, 1, 1, 3, 0), 1), expected)


if __name__ == '__main__':
    unittest.main()
