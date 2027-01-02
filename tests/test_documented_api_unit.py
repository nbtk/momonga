"""
What is public is in the README, which is what stays compatible.

docs/development.md promises what the README describes. A name that is missing
there is promised to nobody, so each of those is listed here on purpose.

Run:
  python -m unittest tests/test_documented_api_unit.py -v
"""
import inspect
import pathlib
import re
import unittest

import momonga

ROOT = pathlib.Path(__file__).parent.parent
NOT_PROMISED = {'EchonetProperty', 'EchonetPropertyWithData', 'session_manager',
                'DayForHistoricalData1', 'TimeForHistoricalData2', 'TimeForHistoricalData3'}


def _public(names):
    return {name for name in names if not name.startswith('_')}


def _plain(signature):
    """Without the annotations' module names, quotes and spaces."""
    return re.sub(r"datetime\.(?=datetime)|momonga\.(?:\w+\.)?|collections\.abc\.|typing\.|['\s]", '', signature)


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
        self.assertEqual(self._missing(names), NOT_PROMISED)

    def test_the_headings_have_the_arguments_of_the_code(self):
        headings = re.findall(r'^## (?:async )?(momonga|AsyncMomonga)\.(\w+)\((.*)\)$',
                              self.readme, re.M)
        self.assertGreater(len(headings), 30)
        for owner, name, arguments in headings:
            with self.subTest(name='%s.%s' % (owner, name)):
                cls = momonga.AsyncMomonga if owner == 'AsyncMomonga' else momonga.Momonga
                what = getattr(momonga, name) if name in momonga.__all__ else getattr(cls, name)
                sig = inspect.signature(what)
                own = [p for p in sig.parameters.values() if p.name != 'self']
                if name == 'request_to_set':     # the README says dict for its TypedDicts
                    own = [p.replace(annotation=inspect.Parameter.empty) for p in own]
                    arguments = re.sub(r': [^,=]+(?= =|,|$)', '', arguments).replace(' = ', '=')
                code = sig.replace(parameters=own, return_annotation=inspect.Signature.empty)
                self.assertEqual(_plain(arguments), _plain(str(code)[1:-1]))

    def test_what_is_not_promised_is_said_to_be(self):
        development = (ROOT / 'docs' / 'development.md').read_text(encoding='utf-8')
        for name in NOT_PROMISED:
            with self.subTest(name=name):
                self.assertIn(name, development)
