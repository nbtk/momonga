import datetime
import inspect
from collections.abc import Callable
from typing import Any

from .momonga_echonet_enum import EchonetPropertyCode
from .momonga_exception import MomongaResponseNotExpected, MomongaValueError

_CUMULATIVE_ENERGY_MISSING = 0xFFFFFFFE
# not measured, overflow, underflow. The energies have no codes for the last two.
_NOT_A_POWER = (0x7FFFFFFE, 0x7FFFFFFF, -0x80000000)
_NOT_A_CURRENT = (0x7FFE, 0x7FFF, -0x8000)
# what a history holds for its day or its time until one has been set
_DAY_NOT_SET = 0xFF
_YEAR_NOT_SET = 0xFFFF


# the meter is in Japan and its clock is set to that, wherever this runs
_JAPAN = datetime.timezone(datetime.timedelta(hours=9), 'JST')


def now_in_japan() -> datetime.datetime:
    return datetime.datetime.now(_JAPAN).replace(tzinfo=None)


def _as_the_meter_has_it(timestamp: datetime.datetime) -> datetime.datetime:
    if timestamp.tzinfo is None:
        return timestamp
    return timestamp.astimezone(_JAPAN).replace(tzinfo=None)


def _require_edt(edt: bytes | None, at_least: int, what: str) -> None:
    """Refuse an EDT too short for the property it claims to carry.

    int.from_bytes of a short slice is a number, not an error, so a meter that
    declares a shorter PDC than the property needs reads as a plausible wrong
    value: three bytes of a four-byte cumulative energy comes back 256 times
    small, and a truncated historical series comes back padded with readings
    of zero. The raw-value fallback in get_notification cannot see that, because
    it is looking for an exception.
    """
    if edt is None or len(edt) < at_least:
        raise MomongaResponseNotExpected(
            'The EDT for %s is %s bytes long but %d are needed.'
            % (what, 'no' if edt is None else len(edt), at_least))


def _scaled_energy(raw: int,
                   energy_unit: int | float,
                   energy_coefficient: int,
                   ) -> int | float | None:
    """A cumulative energy reading in kWh, or None where the meter has none."""
    if raw == _CUMULATIVE_ENERGY_MISSING:
        return None
    # the finest unit is 0.0001 kWh; what a float has beyond that is noise
    return round(raw * energy_unit * energy_coefficient, 4)


def _history_time(edt: bytes) -> datetime.datetime | None:
    """The time a history starts from, or None where none has been set."""
    year = int.from_bytes(edt[0:2], 'big')
    if year == _YEAR_NOT_SET:
        return None
    return datetime.datetime(year, edt[2], edt[3], edt[4], edt[5])


def _earlier(timestamp: datetime.datetime | None, minutes: int) -> datetime.datetime | None:
    return None if timestamp is None else timestamp - datetime.timedelta(minutes=minutes)


def _both_directions(edt: bytes, energy_unit: int | float, energy_coefficient: int) -> dict[str, int | float | None]:
    return {'normal direction': _scaled_energy(int.from_bytes(edt[0:4], 'big'), energy_unit, energy_coefficient),
            'reverse direction': _scaled_energy(int.from_bytes(edt[4:8], 'big'), energy_unit, energy_coefficient)}


def _both_ways(edt: bytes, energy_unit: int | float, energy_coefficient: int, minutes: int,
               ) -> list[dict[str, datetime.datetime | None | dict[str, int | float | None]]]:
    _require_edt(edt, 7, 'a historical cumulative energy')
    _require_edt(edt, 7 + edt[6] * 8, 'a historical cumulative energy of %d points' % edt[6])
    first = _history_time(edt)
    return [{'timestamp': _earlier(first, i * minutes),
             'cumulative energy': _both_directions(edt[7 + i * 8:], energy_unit, energy_coefficient)}
            for i in range(edt[6])]


def named(epc: int) -> EchonetPropertyCode | int:
    try:
        return EchonetPropertyCode(epc)
    except ValueError:
        return epc


class EchonetProperty:
    """A property code on its own, which is what asking for one takes."""

    def __init__(self,
                 epc: EchonetPropertyCode | int,
                 ) -> None:
        self.epc = epc


class EchonetPropertyWithData:
    """A property code with its value as the meter sends it, undecoded.

    edt is None where the frame carried a code and no data.
    """

    def __init__(self,
                 epc: EchonetPropertyCode | int,
                 edt: bytes | None = None,
                 ) -> None:
        self.epc = epc
        self.edt = edt


class EchonetDataParser:
    @classmethod
    def parse_operation_status(cls, edt: bytes) -> bool | None:
        _require_edt(edt, 1, 'an operation status')
        return {b'\x30': True, b'\x31': False}.get(edt)

    @classmethod
    def parse_installation_location(cls, edt: bytes) -> str:
        _require_edt(edt, 1, 'an installation location')
        code = edt[0]
        if code == 0x00:
            location = 'location not set'
        elif code == 0x01:
            # this code says the position follows, and the spec sizes the
            # property at seventeen bytes when it does
            _require_edt(edt, 17, 'an installation location carrying a position')
            location = 'location information: ' + edt[1:].hex()
        elif 0x02 <= code <= 0x07:  # reserved for future use
            location = 'not implemented'
        elif 0x08 <= code <= 0x7F:
            location_map = {
                1: 'living room',
                2: 'dining room',
                3: 'kitchen',
                4: 'bathroom',
                5: 'toilet',
                6: 'washroom',
                7: 'hallway',
                8: 'room',
                9: 'stairs',
                10: 'entrance',
                11: 'storage room',
                12: 'garden/perimeter',
                13: 'garage',
                14: 'veranda',
                15: 'other',
            }
            location_code = code >> 3
            location = location_map[location_code]
            location += ' ' + str(code & 0x07)
        elif 0x80 <= code <= 0xFE:  # left to whoever installs the meter
            location = 'user defined: %02x' % code
        elif code == 0xFF:
            location = 'location not fixed'
        else:
            location = 'unknown'

        return location

    @classmethod
    def parse_standard_version_information(cls, edt: bytes) -> str:
        _require_edt(edt, 4, 'a standard version')
        return ''.join(chr(b) for b in edt[:2] if b) + chr(edt[2]) + '.' + str(edt[3])

    @classmethod
    def parse_fault_status(cls, edt: bytes) -> bool | None:
        _require_edt(edt, 1, 'a fault status')
        return {b'\x41': True, b'\x42': False}.get(edt)

    @classmethod
    def parse_manufacturer_code(cls, edt: bytes) -> bytes:
        _require_edt(edt, 3, 'a manufacturer code')
        return edt

    @classmethod
    def parse_serial_number(cls, edt: bytes) -> str:
        _require_edt(edt, 12, 'a serial number')
        return edt.decode()

    @classmethod
    def parse_current_time_setting(cls, edt: bytes) -> datetime.time:
        _require_edt(edt, 2, 'a time setting')
        return datetime.time(edt[0], edt[1])

    @classmethod
    def parse_current_date_setting(cls, edt: bytes) -> datetime.date:
        _require_edt(edt, 4, 'a date setting')
        return datetime.date(int.from_bytes(edt[0:2], 'big'), edt[2], edt[3])

    @classmethod
    def parse_property_map(cls, edt: bytes) -> set[EchonetPropertyCode | int]:
        _require_edt(edt, 1, 'a property map')
        num_of_properties = edt[0]
        # under 16 the codes are listed one per byte; from 16 they arrive as a
        # 16-byte bitmap, so the count says how long the EDT has to be
        _require_edt(edt, 1 + (num_of_properties if num_of_properties < 16 else 16),
                     'a property map of %d properties' % num_of_properties)
        if num_of_properties < 16:
            return {named(epc) for epc in edt[1:1 + num_of_properties]}  # the rest may be padding
        return {named(((bit + 8) << 4) + i) for i, b in enumerate(edt[1:]) for bit in range(8) if b >> bit & 1}

    @classmethod
    def parse_route_b_id(cls, edt: bytes) -> dict[str, bytes]:
        _require_edt(edt, 16, 'a route B id')
        return {'manufacturer code': edt[1:4], 'authentication id': edt[4:]}

    @classmethod
    def parse_one_minute_measured_cumulative_energy(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> dict[str, datetime.datetime | dict[str, int | float | None]]:
        _require_edt(edt, 15, 'a one minute cumulative energy')
        timestamp = datetime.datetime(int.from_bytes(edt[0:2], 'big'),
                                      edt[2], edt[3], edt[4], edt[5], edt[6])

        return {'timestamp': timestamp, 'cumulative energy': _both_directions(edt[7:], energy_unit, energy_coefficient)}

    @classmethod
    def parse_coefficient_for_cumulative_energy(cls, edt: bytes) -> int:
        _require_edt(edt, 4, 'a cumulative energy coefficient')
        return int.from_bytes(edt, 'big')

    @classmethod
    def parse_number_of_effective_digits_for_cumulative_energy(cls, edt: bytes) -> int:
        _require_edt(edt, 1, 'a number of effective digits')
        return int.from_bytes(edt, 'big')

    @classmethod
    def parse_measured_cumulative_energy(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> int | float | None:
        _require_edt(edt, 4, 'a cumulative energy')
        return _scaled_energy(int.from_bytes(edt, 'big'),
                              energy_unit, energy_coefficient)

    @classmethod
    def parse_unit_for_cumulative_energy(cls, edt: bytes) -> int | float:
        _require_edt(edt, 1, 'a cumulative energy unit')
        unit_index = int.from_bytes(edt, 'big')
        unit_map = {0x00: 1,
                    0x01: 0.1,
                    0x02: 0.01,
                    0x03: 0.001,
                    0x04: 0.0001,
                    0x0A: 10,
                    0x0B: 100,
                    0x0C: 1000,
                    0x0D: 10000}
        unit = unit_map.get(unit_index)
        if unit is None:
            raise MomongaResponseNotExpected('The unit obtained for cumulative energy (%X) is not defined.' % unit_index)

        return unit

    @classmethod
    def parse_historical_cumulative_energy_1(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> list[dict[str, datetime.datetime | int | float | None]]:
        _require_edt(edt, 2 + 48 * 4, 'a historical cumulative energy 1')
        day = int.from_bytes(edt[0:2], 'big')
        midnight = None
        if day != _DAY_NOT_SET:
            midnight = (datetime.datetime.combine(now_in_japan().date(), datetime.time.min)
                        - datetime.timedelta(days=day))
        energy_data_points = edt[2:]
        historical_cumulative_energy: list[dict[str, datetime.datetime | int | float | None]] = []
        for i in range(48):
            j = i * 4
            cumulative_energy = _scaled_energy(int.from_bytes(energy_data_points[j:j + 4], 'big'),
                                                energy_unit, energy_coefficient)
            timestamp = None if midnight is None else midnight + datetime.timedelta(minutes=30 * i)
            historical_cumulative_energy.append({'timestamp': timestamp, 'cumulative energy': cumulative_energy})

        return historical_cumulative_energy

    @classmethod
    def parse_day_for_historical_data_1(cls, edt: bytes) -> int | None:
        _require_edt(edt, 1, 'a day for historical data 1')
        day = int.from_bytes(edt, 'big')
        return None if day == _DAY_NOT_SET else day

    @classmethod
    def parse_instantaneous_power(cls, edt: bytes) -> int | None:
        _require_edt(edt, 4, 'an instantaneous power')
        power = int.from_bytes(edt, 'big', signed=True)
        return None if power in _NOT_A_POWER else power

    @classmethod
    def parse_instantaneous_current(cls, edt: bytes) -> dict[str, float | None]:
        _require_edt(edt, 4, 'an instantaneous current')
        currents: list[float | None] = []
        for raw in (edt[0:2], edt[2:4]):
            current = int.from_bytes(raw, 'big', signed=True)
            currents.append(None if current in _NOT_A_CURRENT
                            else current / 10)  # to Ampere
        return {'r phase current': currents[0], 't phase current': currents[1]}

    @classmethod
    def parse_cumulative_energy_measured_at_fixed_time(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> dict[str, datetime.datetime | int | float | None]:
        _require_edt(edt, 11, 'a cumulative energy at a fixed time')
        timestamp = datetime.datetime(int.from_bytes(edt[0:2], 'big'),
                                      edt[2], edt[3], edt[4], edt[5], edt[6])
        cumulative_energy = _scaled_energy(int.from_bytes(edt[7:], 'big'),
                                            energy_unit, energy_coefficient)
        return {'timestamp': timestamp, 'cumulative energy': cumulative_energy}

    @classmethod
    def parse_historical_cumulative_energy_2(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> list[dict[str, datetime.datetime | None |
                         dict[str, int | float | None]]]:
        return _both_ways(edt, energy_unit, energy_coefficient, 30)

    @classmethod
    def parse_time_for_historical_data_2(cls, edt: bytes) -> dict[str, datetime.datetime | None | int]:
        _require_edt(edt, 7, 'a time for historical data 2')
        return {'timestamp': _history_time(edt),
                'number of data points': edt[6]}

    @classmethod
    def parse_historical_cumulative_energy_3(
            cls,
            edt: bytes,
            energy_unit: int | float,
            energy_coefficient: int,
    ) -> list[dict[str, datetime.datetime | None |
                        dict[str, int | float | None]]]:
        return _both_ways(edt, energy_unit, energy_coefficient, 1)

    @classmethod
    def parse_time_for_historical_data_3(cls, edt: bytes) -> dict[str, datetime.datetime | None | int]:
        _require_edt(edt, 7, 'a time for historical data 3')
        return {'timestamp': _history_time(edt),
                'number of data points': edt[6]}


PARSER_MAP: dict[EchonetPropertyCode | int, Callable[..., Any]] = {
    EchonetPropertyCode.operation_status: EchonetDataParser.parse_operation_status,
    EchonetPropertyCode.installation_location: EchonetDataParser.parse_installation_location,
    EchonetPropertyCode.standard_version_information: EchonetDataParser.parse_standard_version_information,
    EchonetPropertyCode.fault_status: EchonetDataParser.parse_fault_status,
    EchonetPropertyCode.manufacturer_code: EchonetDataParser.parse_manufacturer_code,
    EchonetPropertyCode.serial_number: EchonetDataParser.parse_serial_number,
    EchonetPropertyCode.current_time_setting: EchonetDataParser.parse_current_time_setting,
    EchonetPropertyCode.current_date_setting: EchonetDataParser.parse_current_date_setting,
    EchonetPropertyCode.properties_for_status_notification: EchonetDataParser.parse_property_map,
    EchonetPropertyCode.properties_to_set_values: EchonetDataParser.parse_property_map,
    EchonetPropertyCode.properties_to_get_values: EchonetDataParser.parse_property_map,
    EchonetPropertyCode.route_b_id: EchonetDataParser.parse_route_b_id,
    EchonetPropertyCode.one_minute_measured_cumulative_energy: EchonetDataParser.parse_one_minute_measured_cumulative_energy,
    EchonetPropertyCode.coefficient_for_cumulative_energy: EchonetDataParser.parse_coefficient_for_cumulative_energy,
    EchonetPropertyCode.number_of_effective_digits_for_cumulative_energy: EchonetDataParser.parse_number_of_effective_digits_for_cumulative_energy,
    EchonetPropertyCode.measured_cumulative_energy: EchonetDataParser.parse_measured_cumulative_energy,
    EchonetPropertyCode.measured_cumulative_energy_reversed: EchonetDataParser.parse_measured_cumulative_energy,
    EchonetPropertyCode.unit_for_cumulative_energy: EchonetDataParser.parse_unit_for_cumulative_energy,
    EchonetPropertyCode.historical_cumulative_energy_1: EchonetDataParser.parse_historical_cumulative_energy_1,
    EchonetPropertyCode.historical_cumulative_energy_1_reversed: EchonetDataParser.parse_historical_cumulative_energy_1,
    EchonetPropertyCode.day_for_historical_data_1: EchonetDataParser.parse_day_for_historical_data_1,
    EchonetPropertyCode.instantaneous_power: EchonetDataParser.parse_instantaneous_power,
    EchonetPropertyCode.instantaneous_current: EchonetDataParser.parse_instantaneous_current,
    EchonetPropertyCode.cumulative_energy_measured_at_fixed_time: EchonetDataParser.parse_cumulative_energy_measured_at_fixed_time,
    EchonetPropertyCode.cumulative_energy_measured_at_fixed_time_reversed: EchonetDataParser.parse_cumulative_energy_measured_at_fixed_time,
    EchonetPropertyCode.historical_cumulative_energy_2: EchonetDataParser.parse_historical_cumulative_energy_2,
    EchonetPropertyCode.time_for_historical_data_2: EchonetDataParser.parse_time_for_historical_data_2,
    EchonetPropertyCode.historical_cumulative_energy_3: EchonetDataParser.parse_historical_cumulative_energy_3,
    EchonetPropertyCode.time_for_historical_data_3: EchonetDataParser.parse_time_for_historical_data_3,
}

ENERGY_PARSERS: frozenset[Callable[..., Any]] = frozenset(
    fn for fn in PARSER_MAP.values()
    if 'energy_unit' in inspect.signature(fn).parameters
)


class EchonetDataBuilder:
    @classmethod
    def build_edata_to_set_day_for_historical_data_1(cls, day: int = 0) -> bytes:
        if day < 0 or day > 99:
            raise MomongaValueError('The parameter "day" must be between 0 and 99.')

        return day.to_bytes(1, 'big')

    @classmethod
    def build_edata_to_set_time_for_historical_data_2(cls,
                                                      timestamp: datetime.datetime,
                                                      num_of_data_points: int = 12,
                                                      ) -> bytes:
        if num_of_data_points < 1 or num_of_data_points > 12:
            raise MomongaValueError('The parameter "num_of_data_points" must be between 1 and 12.')

        timestamp = _as_the_meter_has_it(timestamp)
        return timestamp.year.to_bytes(2, 'big') + bytes([timestamp.month, timestamp.day, timestamp.hour,
                                                          timestamp.minute // 30 * 30, num_of_data_points])

    @classmethod
    def build_edata_to_set_time_for_historical_data_3(cls,
                                                      timestamp: datetime.datetime,
                                                      num_of_data_points: int = 10,
                                                      ) -> bytes:
        if num_of_data_points < 1 or num_of_data_points > 10:
            raise MomongaValueError('The parameter "num_of_data_points" must be between 1 and 10.')

        timestamp = _as_the_meter_has_it(timestamp)
        return timestamp.year.to_bytes(2, 'big') + bytes([timestamp.month, timestamp.day, timestamp.hour,
                                                          timestamp.minute, num_of_data_points])
