"""
Unit tests for the transmission spacing _init_energy_unit() applies.

Run:
  python -m unittest tests/test_init_energy_unit.py -v
"""
import unittest
from unittest.mock import patch

from momonga.momonga import Momonga
from momonga.momonga_exception import (
    MomongaNeedToReopen,
    MomongaResponseNotExpected,
    MomongaResponseNotPossible,
)
from tests._timebox import TimeBoxedTestCase

INIT = '_init_energy_unit'


def _make_mo():
    mo = Momonga('', '', '/dev/ttyUSB0')
    mo.is_open = True
    return mo


def _trace(mo, coefficient_supported, listed=False):
    events = []

    def unit():
        events.append('E1')
        return 0.1

    def coefficient():
        events.append('D3')
        if not coefficient_supported:
            raise MomongaResponseNotPossible('0xD3 is optional')
        return 1

    def readable():
        events.append('9F')
        if listed is None:
            raise MomongaResponseNotPossible('not even this')
        if isinstance(listed, Exception):
            raise listed
        return {0xD3} if listed else set()

    with patch.object(mo, 'get_unit_for_cumulative_energy', unit), \
         patch.object(mo, 'get_properties_to_get_values', readable), \
         patch.object(mo, 'get_coefficient_for_cumulative_energy', coefficient), \
         patch.object(mo, '_pause', lambda s: events.append('sleep %s' % s)):
        getattr(mo, INIT)()
    return events


class TestTransmissionSpacing(TimeBoxedTestCase):

    def test_the_two_requests_are_spaced_apart(self):
        events = _trace(_make_mo(), coefficient_supported=True)
        self.assertEqual(events, ['E1', 'sleep 5', 'D3', 'sleep 5'])

    def test_finding_out_why_there_is_no_coefficient_is_spaced_too(self):
        events = _trace(_make_mo(), coefficient_supported=False)
        self.assertEqual(events, ['E1', 'sleep 5', 'D3', 'sleep 5', '9F', 'sleep 5'])

    def test_a_coefficient_the_meter_has_but_withholds_is_not_taken_for_one(self):
        # every reading would be out by that factor for the whole session
        mo = _make_mo()
        with self.assertRaises(MomongaNeedToReopen):
            _trace(mo, coefficient_supported=False, listed=True)

    def test_a_meter_that_will_not_say_what_it_has_is_taken_at_its_word(self):
        mo = _make_mo()
        _trace(mo, coefficient_supported=False, listed=None)
        self.assertEqual(mo.energy_coefficient, 1)

    def test_a_list_that_cannot_be_read_does_not_keep_the_meter_from_opening(self):
        mo = _make_mo()
        with self.assertLogs('momonga.momonga', 'WARNING') as logs:
            _trace(mo, coefficient_supported=False, listed=MomongaResponseNotExpected('cut short'))
        self.assertEqual(mo.energy_coefficient, 1)
        self.assertIn('coefficient of 1', logs.output[0])

    def test_a_meter_that_stopped_answering_is_not_taken_to_have_none(self):
        with self.assertRaises(MomongaNeedToReopen):
            _trace(_make_mo(), coefficient_supported=False, listed=MomongaNeedToReopen('silent'))

    def test_an_unsupported_coefficient_falls_back_to_one(self):
        mo = _make_mo()
        _trace(mo, coefficient_supported=False)
        self.assertEqual(mo.energy_coefficient, 1)

    def test_the_unit_and_coefficient_are_stored(self):
        mo = _make_mo()
        _trace(mo, coefficient_supported=True)
        self.assertEqual(mo.energy_unit, 0.1)
        self.assertEqual(mo.energy_coefficient, 1)


if __name__ == '__main__':
    unittest.main()
