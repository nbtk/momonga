from typing import Protocol

from .momonga_echonet_enum import ECHONET_LITE_PORT
from .momonga_response import SkParsedEvent, SkParsedRxUdp


class DeviceStrategy(Protocol):
    """What differs between SK command dialects and a line does not show.

    A command has to be written correctly before anything comes back, and a line
    with a side reads as a wrong one to a parser that expects none. What a
    line does show, such as whether link quality is there, needs no strategy
    of its own: one parser can take both.

    BP35C2 and other Dual Stack Edition modules (such as UDG-1-WSNE) report
    a side of 0 or 1, put the side in EVENT and ERXUDP, and take it in
    SKSCAN and SKSENDTO. BP35A1 does none of those.

    Link quality is not part of it. BP35C2 adds it to ERXUDP after SKSREG
    SA2 1 and UDG-1-WSNE leaves it out even then, so lqi and rssi stay None
    on that one as they do on BP35A1.

    SKINFO tells the two apart. Its last field is the side on BP35C2, 0 or 1,
    and a short address on BP35A1, always 0xFFFE.
    """

    def parse_event(self, parts: list[str]) -> SkParsedEvent | None: ...
    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None: ...
    def skscan_command(self, duration: int) -> list[str]: ...
    def sksendto_args(self, ip6_addr: str, length: int) -> list[str]: ...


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
    def parse_event(self, parts: list[str]) -> SkParsedEvent | None:
        # BP35C2 EVENT format includes SIDE: EVENT num addr side [param]
        # Verified on hardware: b'EVENT 21 FE80:... 0 00\r\n'
        if len(parts) < 3:
            return None
        param = int(parts[4], 16) if len(parts) > 4 else None
        return SkParsedEvent(num=int(parts[1], 16), param=param)

    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None:
        # ERXUDP sender dest rport lport lla [lqi] secured side datalen data
        # Verified on hardware: UDG-1-WSNE omits lqi
        if len(parts) not in (10, 11):
            return None
        _, src_addr, _, _, _, _, *quality, _, _, length, data = parts
        # A line cut short can still have ten fields, with SIDE where the
        # four-digit byte count belongs. One cut inside data has too little.
        if len(length) != 4 or len(data) != 2 * int(length, 16):
            return None
        lqi = int(quality[0], 16) if quality else None
        return SkParsedRxUdp(src_addr=src_addr, data=bytes.fromhex(data),
                             lqi=lqi, rssi=None if lqi is None else round(0.275 * lqi - 104.27, 3))

    def skscan_command(self, duration: int) -> list[str]:
        return ['SKSCAN', '2', 'FFFFFFFF', str(duration), '0']

    def sksendto_args(self, ip6_addr: str, length: int) -> list[str]:
        return ['SKSENDTO', '1', ip6_addr, '%04X' % ECHONET_LITE_PORT, '2', '0', '%04X' % length]


class BP35A1Strategy(DeviceStrategy):
    def parse_event(self, parts: list[str]) -> SkParsedEvent | None:
        if len(parts) < 3:
            return None
        param = int(parts[3], 16) if len(parts) > 3 else None
        return SkParsedEvent(num=int(parts[1], 16), param=param)

    def parse_erxudp(self, parts: list[str]) -> SkParsedRxUdp | None:
        # ERXUDP sender dest rport lport lla secured datalen data
        if len(parts) != 9:
            return None
        _, src_addr, *_, length, data = parts
        if len(data) != 2 * int(length, 16):
            return None
        return SkParsedRxUdp(src_addr=src_addr, data=bytes.fromhex(data))

    def skscan_command(self, duration: int) -> list[str]:
        return ['SKSCAN', '2', 'FFFFFFFF', str(duration)]

    def sksendto_args(self, ip6_addr: str, length: int) -> list[str]:
        return ['SKSENDTO', '1', ip6_addr, '%04X' % ECHONET_LITE_PORT, '2', '%04X' % length]
