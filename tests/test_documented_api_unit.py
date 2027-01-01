"""
What is public is in the README, which is what stays compatible.

docs/development.md promises what the README describes. A name that is missing
there is promised to nobody, so each of those is listed here on purpose.

Run:
  python -m unittest tests/test_documented_api_unit.py -v
"""
import pathlib
import re
import unittest

import momonga

ROOT = pathlib.Path(__file__).parent.parent
NOT_PROMISED = {'EchonetProperty', 'EchonetPropertyWithData', 'session_manager'}
# how the dicts that request_to_set() takes are called for a type checker
ONLY_FOR_TYPES = {'DayForHistoricalData1', 'TimeForHistoricalData2', 'TimeForHistoricalData3'}


def _public(names):
    return {name for name in names if not name.startswith('_')}


class TestThePublicNames(unittest.TestCase):

    def setUp(self):
        self.readme = (ROOT / 'README.md').read_text(encoding='utf-8')

    def _missing(self, names):
        return {name for name in names
                if not re.search(r'(?<!\w)%s(?!\w)' % re.escape(name), self.readme)}

    def test_every_one_is_described_or_known_not_to_be(self):
        mo = momonga.Momonga('', '', '/dev/ttyUSB0')
        names = (set(momonga.__all__) | _public(vars(mo))
                 | _public(dir(momonga.Momonga)) | _public(dir(momonga.AsyncMomonga)))
        self.assertEqual(self._missing(names), NOT_PROMISED | ONLY_FOR_TYPES)

    def test_what_is_not_promised_is_said_to_be(self):
        development = (ROOT / 'docs' / 'development.md').read_text(encoding='utf-8')
        for name in NOT_PROMISED:
            with self.subTest(name=name):
                self.assertIn(name, development)
