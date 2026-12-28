#!/usr/bin/env python3
"""PTT must follow the RADIO, not this program's memory of what it was told.

Runs the real TCP server and serial code against a fake radio on a pty:
    venv/bin/python tests/test_ptt.py
"""
import asyncio
import os
import pty
import sys
import tempfile
import tty

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import TH9800_CAT as app  # noqa: E402

FAIL = []
PTT_ON = bytes.fromhex('AAFD0C8400FFFFFF81FFFF82FFFF0074')   # from Research/TH9800_Packets.xlsx
TX_ICON = {True: bytes.fromhex('AAFD02150116'), False: bytes.fromhex('AAFD02150017')}

CHATTER = bytes.fromhex('AAFD021D001F')      # signal strength 0: harmless traffic


def check(name, ok, detail=''):
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail and not ok else ''))
    if not ok:
        FAIL.append(name)


class FakeRadio:
    """Keys on payload[1] == 0 and reports its TX icon, as the captures show."""

    def __init__(self):
        self.open()
        self.tx = False
        self.got = []
        self.deaf = 0          # ignore this many head packets
        self.silent = False    # never report the icon
        self.mute = False      # hears us, but nothing it says arrives

    def open(self):
        self.fd, slave = pty.openpty()
        tty.setraw(slave)
        self.port = os.ttyname(slave)
        self.slave = slave
        self.buf = b''
        asyncio.get_running_loop().add_reader(self.fd, self.read)

    def unplug(self):
        asyncio.get_running_loop().remove_reader(self.fd)
        os.close(self.fd)
        os.close(self.slave)

    def send(self, data):
        if not self.mute:
            os.write(self.fd, data)

    def read(self):
        self.buf += os.read(self.fd, 4096)
        while len(self.buf) >= 4 and len(self.buf) >= self.buf[2] + 4:
            n = self.buf[2] + 4
            pkt, self.buf = self.buf[:n], self.buf[n:]
            self.got.append(pkt)
            if n == 16:
                if self.deaf:
                    self.deaf -= 1
                    self.send(CHATTER)      # alive, it just missed that one
                    continue
                tx = pkt[4] == 0
                if tx != self.tx:
                    self.tx = tx
                    if not self.silent:
                        self.send(TX_ICON[tx])
            else:
                self.send(CHATTER)      # the real one answers these too


class Client:
    async def open(self, port):
        self.r, self.w = await asyncio.open_connection('127.0.0.1', port)
        assert 'Successful' in await self.cmd('!pass x', 'Login')
        return self

    async def cmd(self, c, want='CMD{'):
        self.w.write(c.encode() + b'\n')
        while True:
            line = await asyncio.wait_for(self.r.readline(), 8)
            if want.encode() in line:
                return line[line.index(want.encode()):].decode().strip()

    def close(self):
        self.w.close()


async def until(cond, timeout=8):
    end = asyncio.get_running_loop().time() + timeout
    while not cond() and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.02)
    return bool(cond())


async def main():
    tmp = tempfile.mkdtemp()
    P = app.SerialProtocol
    P.RTS_STATE_FILE, P.PTT_STATE_FILE = tmp + '/rts', tmp + '/ptt'

    radio = app.SerialRadio(None)
    radio.dpg_enabled = False
    proto = P(radio)
    radio.protocol = proto
    app.protocol = proto
    fake = FakeRadio()
    present = [True]
    app.find_saved_port = lambda any_port=True: fake.port if present[0] else None
    # ptys have no modem lines: keep RTS/DTR as plain attributes
    import serial
    for line in ('rts', 'dtr'):
        setattr(serial.Serial, line, property(
            lambda self, k='_t_' + line: self.__dict__.get(k, True),
            lambda self, v, k='_t_' + line: self.__dict__.__setitem__(k, v)))

    asyncio.create_task(app.TCP.start_tcp_server('127.0.0.1', 0, 'x', proto))
    await until(lambda: app.TCP.tcpserver_ready)
    port = app.TCP.tcpserver_server.sockets[0].getsockname()[1]
    c = await Client().open(port)

    print("1. key and release are confirmed by the radio")
    check("not connected is said", (await c.cmd('!ptt on')).endswith('serial not connected'))
    check("serial connects", (await c.cmd('!serial connect')).endswith('serial connected'))
    r = await c.cmd('!ptt on')
    check("first key confirmed", r.endswith('radio=True True') and fake.tx, r)
    check("key packet matches the capture", fake.got[-1] == PTT_ON, fake.got[-1].hex())

    print("2. other commands during TX do not unkey the radio")
    n = len(fake.got)
    await c.cmd('!vol LEFT 40')
    await c.cmd('!data AAFD0C84FFFFFFFF81FFFF82FFFF008B')     # gateway button release
    await until(lambda: len(fake.got) >= n + 2)
    check("still transmitting after volume + button", fake.tx and len(fake.got) >= n + 2)
    check("RTS change refused while keyed", (await c.cmd('!rts False')).endswith(' True')
          and (await c.cmd('!rts')).endswith(' True') and proto.transport.serial.rts is True)
    r = await c.cmd('!ptt off')
    check("release confirmed", r.endswith('radio=False False') and not fake.tx, r)

    print("3. lost packets are resent")
    fake.deaf = 1
    r = await c.cmd('!ptt on')
    check("lost key resent", fake.tx and r.endswith('radio=True True'), r)
    fake.deaf = 2
    r = await c.cmd('!ptt off')
    check("lost release resent", not fake.tx and r.endswith('radio=False False'), r)
    fake.deaf = 9
    r = await c.cmd('!ptt on')
    check("a key the radio never heard is a failure", r.endswith('radio=False False'), r)
    fake.deaf = 0
    await c.cmd('!ptt off')

    print("4. the mirror no longer swallows a release")
    await c.cmd('!ptt on')
    radio.mic_ptt = False           # the old out-of-sync state
    await c.cmd('!ptt off')
    check("off is always sent", not fake.tx)
    await c.cmd('!ptt on')
    fake.deaf = 5
    r = await c.cmd('!ptt off')
    check("unheard release reported as still TX", r.endswith('radio=True True') and fake.tx, r)
    check("server keeps retrying on its own", await until(lambda: not fake.tx))
    check("and clears the debt", await until(lambda: not radio.release_owed))

    print("5. the radio dropping TX by itself is visible")
    await c.cmd('!ptt on')
    fake.tx = False
    fake.send(TX_ICON[False])
    await asyncio.sleep(0.1)
    r = await c.cmd('!pttstate')
    check("pttstate shows both", 'requested=True radio=False' in r, r)
    await c.cmd('!ptt off')

    print("6. the client dies while keyed")
    c2 = await Client().open(port)
    await c2.cmd('!ptt on')
    check("keyed by second client", fake.tx)
    check("first client still hears the radio", b'\x15\x01' in await c.r.read(65536))
    c2.close()
    check("released", await until(lambda: not fake.tx))
    check("bad command keeps the connection", 'error' in await c.cmd('!data zz'))

    print("7. the serial link dies while keyed")
    await c.cmd('!ptt on')
    present[0] = False
    fake.unplug()
    check("loss noticed", await until(lambda: not proto.is_open()))
    check("off says not connected", (await c.cmd('!ptt off')).endswith('serial not connected'))
    check("release still owed, on disk too", radio.release_owed and P.was_keyed())
    fake.open()                      # radio is still keyed: fake.tx stays True
    fake.got.clear()
    present[0] = True
    check("reconnects and releases by itself", await until(lambda: not fake.tx, 12))
    check("release is the first thing sent", fake.got[0][4] == 0xFF and len(fake.got[0]) == 16)
    check("debt cleared", await until(lambda: not radio.release_owed and not P.was_keyed(), 12))
    r = await c.cmd('!ptt on')
    check("keys normally afterwards", r.endswith('radio=True True'), r)
    await c.cmd('!serial disconnect')
    check("disconnect releases first", not fake.tx)

    print("8. garbled packets, keypad digits, relay position")
    await c.cmd('!serial connect')
    body = bytes([0x0A, 0x01, 0x40, 0x00]) + b'\xff' * 7
    cs = 0
    for b in body:
        cs ^= b
    fake.send(b'\xAA\xFD' + body + bytes([cs]))      # checksum fine, text undecodable
    await asyncio.sleep(0.1)
    check("read loop survives", not proto._read_task.done())
    await c.cmd('!ptt on')
    radio.exe_cmd(cmd=app.RADIO_TX_CMD.MIC_5)
    await asyncio.sleep(0.6)
    check("DTMF keeps TX", fake.tx)
    await c.cmd('!ptt off')
    check("digit's own bytes not left with PTT on", app.RADIO_TX_CMD.MIC_5.data[1] == 0xFF)
    await c.cmd('!rts False')
    r = await c.cmd('!ptt on')
    check("key refused in Radio Controlled, and says why",
          'Radio Controlled' in r and r.endswith('False') and not radio.mic_ptt, r)
    await c.cmd('!rts True')

    print("8b. damaged bytes must not swallow the radio's next report")
    for what, junk in (("length byte too long", 'AAFDFF1D031C'), ("length a bit long", 'AAFD201D031C'),
                       ("bad checksum", 'AAFD021D0300'), ("length too short", 'AAFD001D031C')):
        for split in (False, True):
            n, radio.tx_icon[app.RADIO_VFO.LEFT] = proto.rx_damaged, True
            data = bytes.fromhex(junk) + TX_ICON[False]
            for part in ([data[:9], data[9:]] if split else [data]):
                fake.send(part)
                await asyncio.sleep(0.05)
            check(f"{what}{', in two reads' if split else ''}: TX-off still heard",
                  await until(lambda: radio.tx_icon[app.RADIO_VFO.LEFT] is False, 1))
            check("  and counted", proto.rx_damaged > n)
    n, got = proto.rx_damaged, TX_ICON[True] + TX_ICON[False]
    for i in range(len(got)):
        fake.send(got[i:i + 1])
        await asyncio.sleep(0.005)
    check("clean data one byte at a time is not damage",
          await until(lambda: radio.tx_icon[app.RADIO_VFO.LEFT] is False, 1) and proto.rx_damaged == n)

    print("8c. replies stop while writing still works (USB read errors), port reopened")
    lose = [0]          # how many more times a freshly opened port stays mute
    def find(any_port=True):
        fake.mute = lose[0] > 0
        lose[0] -= 1
        return fake.port
    app.find_saved_port, normal = find, app.find_saved_port
    r = await c.cmd('!ptt on')
    check("keyed", r.endswith('radio=True True'), r)
    opened, fake.mute, lose[0] = getattr(proto, 'opened_at', 0), True, 1
    r = await c.cmd('!ptt off')
    check("release: says no reply, not True or False", 'no reply from the radio' in r
          and r.split()[-1].lower() not in ('true', 'false'), r)
    check("the radio did get the release", not fake.tx)
    check("not taken as released yet", radio.release_owed)
    check("port reopened until the radio answers, then released",
          await until(lambda: not radio.release_owed, 25) and not fake.mute
          and getattr(proto, 'opened_at', 0) > opened and lose[0] == -1, lose)
    await until(lambda: proto._recover_task.done())
    r = await c.cmd('!ptt on')
    check("keys normally afterwards", r.endswith('radio=True True'), r)
    await c.cmd('!ptt off')
    fake.mute, lose[0] = True, 0
    r = await c.cmd('!ptt on')
    check("a key without any reply is refused and released",
          'no reply' in r and not fake.tx and not radio.mic_ptt, r)
    check("and the link comes back", await until(lambda: not radio.release_owed, 15))
    await until(lambda: proto._recover_task.done())
    await c.cmd('!ptt on')
    opened, fake.mute = getattr(proto, 'opened_at', 0), True
    proto._reopens, proto._reopened_at = 5, app.time.monotonic()
    await c.cmd('!ptt off')
    await asyncio.sleep(3)
    check("a radio that stays silent (switched off) is not reopened madly",
          proto.is_open() and getattr(proto, 'opened_at', 0) == opened and radio.release_owed)
    fake.mute = False
    fake.send(TX_ICON[False])
    check("released once it is heard again", await until(lambda: not radio.release_owed, 15))
    app.find_saved_port = normal

    print("8d. two USB read errors with nothing keyed yet: reopened without waiting for a key")
    await until(lambda: proto._recover_task.done())
    tty = os.path.basename(fake.port)
    reports, radio.tx_reports = radio.tx_reports, False     # as after a restart
    log = tmp + '/kernel'
    open(log, 'w').close()
    def kernel(name, what='urb stopped: -32'):
        with open(log, 'a') as f:
            f.write(f'ftdi_sio {name}: usb_serial_generic_read_bulk_callback - {what}\n')
    # The real driver's names have no slash, a test port is /dev/pts/N.
    app.READ_ERROR_RE = __import__('re').compile(r'ftdi_sio (\w+): usb_serial_generic_read_bulk_callback - urb stopped')
    watch = asyncio.create_task(proto.watch_read_errors(('tail', '-n', '0', '-F', log)))
    await asyncio.sleep(0.5)
    opened = proto.opened_at
    kernel('ttyOTHER'); kernel('ttyOTHER'); kernel(tty)
    await asyncio.sleep(0.5)
    check("another port's errors and a first one: left alone", proto.opened_at == opened and proto.is_open()
          and proto._read_errors == 1, proto._read_errors)
    fake.mute = True
    kernel(tty)
    await until(lambda: not proto.is_open(), 3)
    fake.mute = False
    check("the second: reopened by itself", await until(
        lambda: proto.is_open() and proto.opened_at > opened and proto.rx_at > proto.opened_at, 12))
    check("and counts from zero", proto._read_errors == 0)
    await until(lambda: proto._relink_task.done(), 12)
    r = await c.cmd('!ptt on')
    opened = proto.opened_at
    kernel(tty); kernel(tty)
    await asyncio.sleep(2.5)
    check("while keyed the port is left open", r.endswith('True') and proto.is_open() and proto.opened_at == opened and fake.tx, r)
    await c.cmd('!ptt off')
    check("reopened after the release", not fake.tx and await until(
        lambda: proto.is_open() and proto.opened_at > opened, 12))
    await until(lambda: proto._relink_task.done(), 12)
    watch.cancel()

    print("8e. unplugged while idle, plugged in later")
    present[0] = False
    fake.unplug()
    check("link lost", await until(lambda: not proto.is_open()))
    await asyncio.sleep(1.5)
    fake.open()
    present[0] = True
    check("reconnected by itself", await until(proto.is_open, 12))
    await until(lambda: proto._relink_task.done(), 12)
    r = await c.cmd('!ptt on')
    check("keys normally", r.endswith('True') and fake.tx, r)
    await c.cmd('!ptt off')
    check("a disconnect on request", (await c.cmd('!serial disconnect')).endswith('serial disconnected'))
    await asyncio.sleep(2.5)
    check("stays disconnected", not proto.is_open())
    check("connects again on request", (await c.cmd('!serial connect')).endswith('serial connected'))
    radio.tx_reports = reports

    print("9. a radio that never reports TX still works, marked unknown")
    radio.tx_reports, fake.silent = False, True
    radio.tx_icon = dict.fromkeys(radio.tx_icon)
    r = await c.cmd('!ptt on')
    check("key: unknown, not failed", r.endswith('radio=unknown True') and fake.tx, r)
    r = await c.cmd('!ptt off')
    check("release: unknown, not failed", r.endswith('radio=unknown False') and not fake.tx, r)

    print(f"\n{'ALL PASS' if not FAIL else 'FAILED: ' + ', '.join(FAIL)}")


asyncio.run(main())
sys.stdout.flush()
os._exit(1 if FAIL else 0)
