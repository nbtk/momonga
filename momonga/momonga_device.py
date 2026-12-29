from collections.abc import Callable
from enum import Enum
from typing import Protocol

from .momonga_response import SkParsedEvent, SkParsedRxUdp


class DeviceType(Enum):
    """The SK command dialect selected by SKINFO.

    BP35C2 and other Dual Stack Edition modules (such as UDG-1-WSNE) report
    a side of 0 or 1, put the side in EVENT and ERXUDP, and take it in
    SKSCAN and SKSENDTO. BP35A1 does none of those. Holding that difference
    is what DeviceStrategy is for.

    Link quality is not part of it. BP35C2 adds it to ERXUDP after SKSREG
    SA2 1 and UDG-1-WSNE leaves it out even then, so lqi and rssi stay None
    on that one as they do on BP35A1.

    SKINFO tells BP35A1 apart: it answers 0xFFFE, having no side to report.
    These are dialects and not models, so every module with a side comes out
    as BP35C2. BP35C0 and BP35C1 are names here that nothing chooses.
    """
    BP35A1 = 1  # modules without a side; verified on RL7023 Stick-D/IPS only
    BP35C0 = 2  # the module inside BP35C2 and RS-WSUHA-P, handled as BP35C2
    BP35C1 = 3  # Wi-SUN/E-HAN, no strategy
    BP35C2 = 4  # also spoken by RS-WSUHA-P, RL7023 Stick-D/DSS and UDG-1-WSNE


class DeviceStrategy(Protocol):
    """What differs between SK command dialects and a line does not show.

    A command has to be written right before anything comes back, and a line
    with a side reads as a wrong one to a parser that expects none. What a
    line does show, such as whether link quality is there, needs no strategy
    of its own: one parser can take both.
    """
    device_type: DeviceType

    def parse_event(self, parts: list[str]) -> SkParsedEvent | None: ...
    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None: ...
    def skscan_command(self, duration: int) -> list[str]: ...
    def sksendto_args(self, handle: int, ip6_addr: str, port: int, sec: int, side: int, length: int) -> list[str]: ...
    def decode_scan_side(self, extract: Callable[[str], str]) -> int | None: ...


def parse_sk_line(line: str, strategy: DeviceStrategy) -> SkParsedEvent | SkParsedRxUdp | None:
    """Parse a raw Wi-SUN serial line into a typed event object.

    Returns None for lines that are not EVENT or ERXUDP (e.g. OK, EPANDESC).
    """
    parts = line.split()
    if not parts:
        return None

    if parts[0] == 'EVENT':
        try:
            return strategy.parse_event(parts)
        except (ValueError, IndexError):
            return None

    if parts[0] == 'ERXUDP':
        try:
            return strategy.parse_erxudp(parts)
        except (ValueError, IndexError):
            return None

    return None


class BP35C2Strategy(DeviceStrategy):
    device_type = DeviceType.BP35C2

    def parse_event(self, parts: list[str]) -> SkParsedEvent | None:
        # BP35C2 EVENT format includes SIDE: EVENT num addr side [param]
        # Verified on hardware: b'EVENT 21 FE80:... 0 00\r\n'
        if len(parts) < 3:
            return None
        side = int(parts[3], 16) if len(parts) > 3 else None
        param = int(parts[4], 16) if len(parts) > 4 else None
        return SkParsedEvent(num=int(parts[1], 16), src_addr=parts[2], side=side, param=param)

    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None:
        # ERXUDP sender dest rport lport lla [lqi] secured side datalen data
        # Verified on hardware: UDG-1-WSNE omits lqi
        if len(parts) not in (10, 11):
            return None
        _, src_addr, dst_addr, src_port, dst_port, src_mac, *quality, sec, side, length, data = parts
        # A line cut short can still have ten fields, with SIDE where the
        # four-digit byte count belongs. One cut inside data has too little.
        if len(length) != 4 or len(data) != 2 * int(length, 16):
            return None
        lqi = int(quality[0], 16) if quality else None
        return SkParsedRxUdp(
            src_addr=src_addr, dst_addr=dst_addr,
            src_port=int(src_port, 16), dst_port=int(dst_port, 16),
            src_mac=bytes.fromhex(src_mac),
            lqi=lqi, rssi=None if lqi is None else 0.275 * lqi - 104.27,
            sec=int(sec, 16), side=int(side, 16),
            data=bytes.fromhex(data),
        )

    def skscan_command(self, duration: int) -> list[str]:
        return ['SKSCAN', '2', 'FFFFFFFF', str(duration), '0']

    def sksendto_args(self, handle: int, ip6_addr: str, port: int, sec: int, side: int, length: int) -> list[str]:
        return ['SKSENDTO', str(handle), ip6_addr, '%04X' % port, str(sec), str(side), '%04X' % length]

    def decode_scan_side(self, extract: Callable[[str], str]) -> int | None:
        return int(extract('Side:').split(':')[-1], 16)


class BP35A1Strategy(DeviceStrategy):
    device_type = DeviceType.BP35A1

    def parse_event(self, parts: list[str]) -> SkParsedEvent | None:
        if len(parts) < 3:
            return None
        param = int(parts[3], 16) if len(parts) > 3 else None
        return SkParsedEvent(num=int(parts[1], 16), src_addr=parts[2], side=None, param=param)

    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None:
        if len(parts) < 9:
            return None
        return SkParsedRxUdp(
            src_addr=parts[1], dst_addr=parts[2],
            src_port=int(parts[3], 16), dst_port=int(parts[4], 16),
            src_mac=bytes.fromhex(parts[5]),
            sec=int(parts[6], 16), side=None,
            data=bytes.fromhex(parts[8]),
        )

    def skscan_command(self, duration: int) -> list[str]:
        return ['SKSCAN', '2', 'FFFFFFFF', str(duration)]

    def sksendto_args(self, handle: int, ip6_addr: str, port: int, sec: int, side: int, length: int) -> list[str]:
        return ['SKSENDTO', str(handle), ip6_addr, '%04X' % port, str(sec), '%04X' % length]

    def decode_scan_side(self, extract: Callable[[str], str]) -> int | None:
        return None
