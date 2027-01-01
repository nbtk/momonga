"""A Wi-SUN module with a meter behind it, on a local socket.

Opened through pyserial's socket:// it runs everything from the port up for
real - the publisher, the receiver, the session manager and the locks between
them - which is where the faults about who closes what, and when, live.
"""
import contextlib
import socket
import threading
from unittest.mock import patch

from momonga.momonga_echonet_enum import (CONTROLLER_EOJ, ECHONET_LITE_EHD,
                                          SMART_METER_EOJ)

METER = 'FE80:0000:0000:0000:0200:00FF:FE00:0002'
MODULE = 'FE80:0000:0000:0000:0200:00FF:FE00:0001'
_FOUND = ('EVENT 20 %s 0\r\nEPANDESC\r\n  Channel:21\r\n  Channel Page:09\r\n'
          '  Pan ID:8888\r\n  Addr:020000FFFE000002\r\n  LQI:E1\r\n  Side:0\r\n'
          '  PairID:00112233\r\nEVENT 22 %s 0\r\n' % (METER, METER))
_NOT_FOUND = 'EVENT 22 %s 0\r\n' % METER
_SERIES = b'\x00\x00\x00\x01' * 48


@contextlib.contextmanager
def without_the_wait_for_a_real_port():
    """Opening spends two seconds listening for leftovers, and the reader looks
    up once a second, and pyserial sleeps after closing a socket. None of it has anything to do with what is tested here."""
    with patch('momonga.momonga_sk_wrapper._PUBLISHER_READ_TIMEOUT', 0.05), \
         patch('momonga.momonga_sk_wrapper.MomongaSkWrapper._clear_buf', lambda _self: None), \
         patch('serial.urlhandler.protocol_socket.time'):
        yield


class FakeModule:
    """Set `hook` to answer a command yourself: hook(name) returning a string
    replaces the answer, '' withholds it and None leaves it as it is."""

    def __init__(self):
        self._listener = socket.create_server(('127.0.0.1', 0))
        self.url = 'socket://127.0.0.1:%d' % self._listener.getsockname()[1]
        self.commands = []
        self.lines = []
        self.payloads = []
        self.connected = 0
        self.hook = None
        self.pan_found = True
        self.meter_silent = False
        self.day = 0xFF
        self._conn = None
        self._asking = threading.local()
        self._send_lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self._listener.close()
        if self._conn is not None:
            self._conn.close()

    def say(self, text):
        # an answer goes to the connection that asked, however late it is, and
        # what the module says by itself to the one there is now
        conn = getattr(self._asking, 'conn', self._conn)
        with self._send_lock:
            conn.sendall(text.encode())

    def event(self, num, param=''):
        self.say('EVENT %s %s 0%s\r\n' % (num, METER, param and ' ' + param))

    def frame(self, data):
        self.say('ERXUDP %s %s 0E1A 0E1A 020000FFFE000002 E1 1 0 %04X %s\r\n'
                 % (METER, MODULE, len(data), data.hex().upper()))

    def count(self, name):
        return self.commands.count(name)

    def _accept(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self._conn = conn
            self.connected += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        self._asking.conn = conn
        buf = b''
        try:
            while chunk := conn.recv(4096):
                buf += chunk
                while (taken := self._take_command(buf)) is not None:
                    name, payload, buf = taken
                    self._answer(name, payload)
        except OSError:
            pass
        finally:
            conn.close()
            self.connected -= 1

    def _take_command(self, buf):
        buf = buf.lstrip(b'\r\n')
        if buf.startswith(b'SKSENDTO'):
            parts = buf.split(b' ', 7)
            if len(parts) < 8 or len(parts[7]) < (size := int(parts[6], 16)):
                return None
            self.lines.append(b' '.join(parts[:7]).decode())
            return 'SKSENDTO', parts[7][:size], parts[7][size:]
        line, found, rest = buf.partition(b'\r')
        if not found:
            return None
        self.lines.append(line.decode())
        return line.split()[0].decode(), b'', rest

    def _answer(self, name, payload):
        self.commands.append(name)
        if name == 'SKSENDTO':
            self.payloads.append(payload)
        if self.hook is not None and (answer := self.hook(name)) is not None:
            if answer:
                self.say(answer)
            return
        if name == 'ROPT':
            self.say('OK 01\r')
        elif name == 'SKINFO':
            self.say('EINFO %s 020000FFFE000001 21 FFFF 0\r\nOK\r\n' % MODULE)
        elif name == 'SKSCAN':
            self.say('OK\r\n' + (_FOUND if self.pan_found else _NOT_FOUND))
        elif name == 'SKLL64':
            self.say(METER + '\r\n')
        elif name == 'SKJOIN':
            self.say('OK\r\nEVENT 25 %s 0\r\n' % METER)
        elif name == 'SKTERM':
            self.say('OK\r\nEVENT 27 %s 0\r\n' % METER)
        elif name == 'SKSENDTO':
            self.say('EVENT 21 %s 0 00\r\nOK\r\n' % METER)
            if not self.meter_silent and payload[10] in (0x61, 0x62):
                self.frame(self._meter_says(payload))
        else:
            self.say('OK\r\n')

    def _meter_says(self, request):
        out, cur = b'', 12
        for _ in range(request[11]):
            epc, pdc = request[cur], request[cur + 1]
            edt = request[cur + 2:cur + 2 + pdc]
            cur += 2 + pdc
            value = b''
            if request[10] == 0x61 and epc == 0xE5:
                self.day = edt[0]
            elif request[10] == 0x62:
                value = {0xE1: b'\x01', 0xD3: b'\x00\x00\x00\x01',
                         0xE7: b'\x00\x00\x01\xf4', 0xE5: bytes([self.day]),
                         0xE2: bytes([0, self.day]) + _SERIES}[epc]
            out += bytes([epc, len(value)]) + value
        return (ECHONET_LITE_EHD + request[2:4] + SMART_METER_EOJ + CONTROLLER_EOJ
                + bytes([request[10] + 0x10, request[11]]) + out)
