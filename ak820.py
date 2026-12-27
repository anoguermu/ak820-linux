#!/usr/bin/env python3
"""AJAZZ AK820 Pro (USB 0c45:8009, 2.4 GHz dongle 0c45:fdfd) RGB + TFT screen tool for Linux.

Protocol recovered from the vendor's DeviceDriver.exe v1.0.0.5:
  - commands: 64-byte HID feature reports on the vendor interface (usage page 0xff13)
  - screen data: 4096-byte output reports on the vendor interface (usage page 0xff68)
  - through the dongle: 32-byte output reports on its vendor interface (usage page 0xff60); effects and clock only
"""
import argparse, array, colorsys, fcntl, glob, math, os, select, shutil, subprocess, sys, time

__version__ = "0.5.0"

VID_PIDS = {(0x0C45, 0x8009), (0x0C45, 0x800A)}  # keyboard on the USB cable
DONGLE_IDS = {(0x0C45, 0xFDFD)}                  # 2.4 GHz receiver
# same text as 70-ak820.rules (selftest checks), so a packaged copy without that file can still install it
RULE_PATH = "/etc/udev/rules.d/70-ak820.rules"
UDEV_RULE = "# AJAZZ AK820 Pro: let the logged-in user open its hidraw nodes (used by ak820.py)\n" + "".join(
    f'KERNEL=="hidraw*", ATTRS{{idVendor}}=="{v:04x}", ATTRS{{idProduct}}=="{p:04x}", TAG+="uaccess"\n'
    for v, p in sorted(VID_PIDS | DONGLE_IDS))
DELAY = 0.035  # <cmd_delaytime value="35"/> from the vendor's rgb-keyboard.xml
W = H = 128    # <screen width="128" height="128" gif_headlength="256" gif_maxframes="140"/>
HEAD, MAX_FRAMES, CHUNK = 256, 140, 4096

# mode id -> (name, flags).  flags from the vendor's default table: 1=brightness 2=speed
# 4=horizontal direction 8=vertical direction 0x10=color 0x20=rainbow.
# Direction, tested on hardware: 0/3 = left->right (rolling) or down (scrolling), 1/2 = the reverse.
MODES = {
    0: ("off", 0x00), 1: ("static", 0x31), 2: ("singleon", 0x33), 3: ("singleoff", 0x33),
    4: ("glittering", 0x33), 5: ("falling", 0x33), 6: ("colourful", 0x03), 7: ("breath", 0x33),
    8: ("spectrum", 0x03), 9: ("outward", 0x33), 10: ("scrolling", 0x3B), 11: ("rolling", 0x37),
    12: ("rotating", 0x37), 13: ("explode", 0x33), 14: ("launch", 0x33), 15: ("ripples", 0x33),
    16: ("flowing", 0x37), 17: ("pulsating", 0x33), 18: ("tilt", 0x37), 19: ("shuttle", 0x33),
}
MODE_BY_NAME = {n: i for i, (n, _) in MODES.items()}

# key name -> light_index, from the vendor's layouts/rgb-keyboard.xml
KEYS = dict(
    esc=1, f1=2, f2=3, f3=4, f4=5, f5=6, f6=7, f7=8, f8=9, f9=10, f10=11, f11=12, f12=13, delete=119,
    grave=19, **{"1": 20, "2": 21, "3": 22, "4": 23, "5": 24, "6": 25, "7": 26, "8": 27, "9": 28, "0": 29},
    minus=30, equal=31, backspace=103, home=117,
    tab=37, q=38, w=39, e=40, r=41, t=42, y=43, u=44, i=45, o=46, p=47, lbracket=48, rbracket=49,
    backslash=67, pgup=118,
    capslock=55, a=56, s=57, d=58, f=59, g=60, h=61, j=62, k=63, l=64, semicolon=65, quote=66,
    enter=85, pgdn=121,
    lshift=73, z=74, x=75, c=76, v=77, b=78, n=79, m=80, comma=81, period=82, slash=83, rshift=84, up=101,
    lctrl=91, win=92, lalt=93, space=94, ralt=95, fn=96, rctrl=98, left=99, down=100, right=102,
)
ROW_ENDS = {"delete", "home", "pgup", "pgdn", "up", "right"}  # last key of each row, in KEYS order


def ioc(nr, size):  # _IOC(_IOC_READ|_IOC_WRITE, 'H', nr, size)
    return (3 << 30) | (size << 16) | (ord("H") << 8) | nr


def parse_descriptor(desc):
    """(first usage page, bytes per output report) of a HID report descriptor."""
    page, size, count, bits, i = None, 0, 0, 0, 0
    while i < len(desc):
        n = (0, 1, 2, 4)[desc[i] & 3]
        tag, val = desc[i] & 0xFC, int.from_bytes(desc[i + 1:i + 1 + n], "little")
        if tag == 0x04 and page is None:
            page = val
        elif tag == 0x74:
            size = val
        elif tag == 0x94:
            count = val
        elif tag == 0x90:
            bits += size * count
        i += 1 + n
    return page, bits // 8


def interfaces(ids):
    """{first usage page: (/dev path, bytes per output report)} of the plugged-in USB devices with these ids."""
    found = {}
    for node in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            ue = open(node + "/device/uevent").read()
            desc = open(node + "/device/report_descriptor", "rb").read()
        except OSError:  # unplugged meanwhile
            continue
        hid_id = next(l for l in ue.splitlines() if l.startswith("HID_ID=")).split("=")[1]
        _, vid, pid = (int(x, 16) for x in hid_id.split(":"))
        if (vid, pid) in ids:
            page, size = parse_descriptor(desc)
            found.setdefault(page, ("/dev/" + os.path.basename(node), size))
    return found


def connection():
    """How the keyboard can be reached now, or None:
    "cable", "web" (cable, but the firmware of AJAZZ's web driver: same USB ids, other interfaces and protocol),
    or "dongle" (plugged in; the keyboard may be asleep or off)."""
    wired = interfaces(VID_PIDS)
    if 0xFF67 in wired and 0xFF68 in wired:
        return "web"
    if 0xFF13 in wired:
        return "cable"
    return "dongle" if 0xFF60 in interfaces(DONGLE_IDS) else None


def connect():
    """The keyboard over the USB cable if it is there, else through the dongle."""
    return {"web": WebKbd, "dongle": Dongle}.get(connection(), Kbd)()


def usb_id(hidraw):
    """(vid, pid, version) of the USB device behind a /dev/hidrawN path."""
    dev = os.path.realpath(f"/sys/class/hidraw/{os.path.basename(hidraw)}/device") + "/../../"
    return tuple(int(open(dev + f).read(), 16) for f in ("idVendor", "idProduct", "bcdDevice"))


class NoPermission(SystemExit):
    """The keyboard is there but this user may not open it; exits like sys.exit, the GUI catches it to offer setup."""


def open_hidraw(usage_page, ids=VID_PIDS):
    found = interfaces(ids)
    if usage_page not in found:
        vendor = [f"{p:04x}" for p in sorted(p for p in found if p) if p >= 0xFF00]
        if found:
            sys.exit(f"this AK820 firmware is not supported yet (no interface {usage_page:04x}, it has: "
                     f"{' '.join(vendor) or 'none'}); please report this line in a GitHub issue")
        sys.exit("AK820 not found (USB cable or 2.4 GHz dongle plugged in?)")
    path = found[usage_page][0]
    try:
        return os.open(path, os.O_RDWR)
    except PermissionError:
        raise NoPermission(f"no permission to open {path}; run 'ak820 setup' once to allow your user")


def setup():
    """Install UDEV_RULE and apply it to the plugged-in keyboard. Asks for the password via pkexec (sudo without it)."""
    script = ('cat > "$1" && chmod 644 "$1" && udevadm control --reload && '
              'udevadm trigger --subsystem-match=hidraw && udevadm settle')
    cmd = ["sh", "-c", script, "sh", RULE_PATH]
    if os.geteuid():
        cmd = (["pkexec"] if shutil.which("pkexec") else ["sudo"]) + cmd
    if subprocess.run(cmd, input=UDEV_RULE.encode()).returncode:
        sys.exit("udev rule not installed (password dialog cancelled?)")


class Kbd:
    NAME, MISSING = "USB cable", ()  # MISSING: commands this connection can't do
    FADE = 0.8  # music: how much of the light is left after 60 ms without sound

    def __init__(self):
        self.fd = open_hidraw(0xFF13)
        self.lcd = None

    def close(self):
        os.close(self.fd)
        if self.lcd is not None:
            os.close(self.lcd)

    def info(self):
        """(vid, pid, firmware version) of the keyboard."""
        return usb_id(interfaces(VID_PIDS)[0xFF13][0])

    def feature(self, data, readback=True, delay=DELAY):
        """Mirrors the vendor's send routine: sleep, SetFeature(65 bytes), sleep, GetFeature."""
        for off in range(0, len(data), 64):
            time.sleep(delay)
            fcntl.ioctl(self.fd, ioc(0x06, 65), b"\0" + data[off:off + 64].ljust(64, b"\0"))
            if readback:
                time.sleep(delay)
                fcntl.ioctl(self.fd, ioc(0x07, 65), bytearray(65))

    def cmd(self, op, count=0, extra=b"", readback=True, delay=DELAY):
        """0x04 <op> header; byte 8 (and 9) = number of 64-byte (or 4 KiB) data packets that follow."""
        p = bytearray(64)
        p[0], p[1] = 0x04, op
        p[2:2 + len(extra)] = extra
        p[8], p[9] = count & 0xFF, count >> 8
        self.feature(bytes(p), readback, delay)

    def lcd_write(self, chunk):
        if self.lcd is None:
            self.lcd = open_hidraw(0xFF68)
        os.write(self.lcd, b"\0" + chunk)
        if select.select([self.lcd], [], [], 0.3)[0]:  # vendor waits up to 300 ms for an ack
            os.read(self.lcd, 64)

    def set_mode(self, mode, rgb=None, brightness=5, speed=3, direction=0):
        """Built-in effect; rgb=None means rainbow."""
        self.cmd(0x18)
        self.cmd(0x13, 1)
        self.feature(light_packet(mode, rgb or (255, 0, 0), rgb is None, brightness, speed, direction),
                     readback=False)
        self.cmd(0x02)
        self.cmd(0xF0, readback=False)

    def set_keys(self, colors, brightness=5):
        """colors: {light_index: (r,g,b)}. Vendor sequence: custom mode 0x80 + brightness, then the colors."""
        p = bytearray(64); p[0], p[9] = 0x80, brightness; p[14:16] = b"\xaa\x55"
        for op, count, data in ((0x13, 1, bytes(p)), (0x23, 9, keys_packet(colors))):
            self.cmd(0x18)
            self.cmd(op, count)
            self.feature(data, readback=False)
            self.cmd(0x02)
            self.cmd(0xF0, readback=False)

    def upload_screen(self, blob, progress=lambda i, n: None):
        n = len(blob) // CHUNK
        self.cmd(0x18)
        self.cmd(0x72, n, extra=b"\x01")  # byte 2 = screen slot (gif_count=1)
        for i in range(n):
            self.lcd_write(blob[i * CHUNK:(i + 1) * CHUNK])
            progress(i + 1, n)
        self.cmd(0x02)

    def live(self, colors):
        """One real-time frame, as the vendor's music page sends it: no session, not saved to flash."""
        self.cmd(0x20, 8, delay=0.005)
        self.feature(live_packet(colors), readback=False, delay=0.002)
        self.cmd(0x02, delay=0.005)

    def sync_time(self):
        self.cmd(0x18)
        self.cmd(0x28, 1)
        self.feature(time_packet(time.localtime()))
        self.cmd(0x02)


class Dongle:
    """The keyboard through its 2.4 GHz receiver: one 32-byte report per command, which the keyboard echoes back."""
    NAME, MISSING = "2.4 GHz dongle", ("keys", "screen", "music")
    TRIES, TIMEOUT = 3, 0.4  # replies take ~15 ms; no reply at all means asleep, off or not in 2.4G mode

    def __init__(self, fd=None):
        self.fd = open_hidraw(0xFF60, DONGLE_IDS) if fd is None else fd

    def close(self):
        os.close(self.fd)

    def send(self, op, data=b""):
        """Send one command and return the keyboard's 32-byte reply."""
        frame = dongle_frame(op, data)
        while select.select([self.fd], [], [], 0)[0]:  # drop what was queued before this command
            os.read(self.fd, 64)
        for _ in range(self.TRIES):
            os.write(self.fd, b"\0" + frame)
            end = time.monotonic() + self.TIMEOUT
            while select.select([self.fd], [], [], max(0, end - time.monotonic()))[0]:
                r = os.read(self.fd, 64)
                # every program that has the dongle open gets every reply, so skip the ones to other commands
                if len(r) == 32 and r[0] == op and r[2] == frame[2] and r[31] == sum(r[:31]) & 0xFF:
                    return r
        sys.exit("the keyboard did not answer through the dongle (switch on 2.4G? press a key to wake it up)")

    def info(self):
        """(vid, pid, firmware version) of the keyboard, not of the dongle."""
        r = self.send(0x02)
        return tuple(int.from_bytes(r[i:i + 2], "little") for i in (7, 9, 11))

    def set_mode(self, mode, rgb=None, brightness=5, speed=3, direction=0):
        """Built-in effect; rgb=None means rainbow."""
        self.send(0x05, light_packet(mode, rgb or (255, 0, 0), rgb is None, brightness, speed, direction)[:16])

    def sync_time(self):
        self.send(0x0C, dongle_time(time.localtime()))

    def missing(self, *_):
        sys.exit("this needs the USB cable (the dongle only does effects and clock)")

    set_keys = upload_screen = live = missing


class WebKbd:
    """The keyboard on the cable with the firmware AJAZZ's web driver talks to (0xff67 + 0xff68, no 0xff13).
    A command is output reports of aa, op, length, offset (2 bytes), 0, last?, 0, data; each is answered 55, op, ..."""
    NAME, MISSING = "USB cable (web-driver firmware)", ("keys",)
    FADE = 0.6  # takes twice the frames per second, so the light can fall faster without flicker

    def __init__(self):
        found = interfaces(VID_PIDS)
        self.size, self.bulk_size = found[0xFF68][1], found[0xFF67][1]
        self.fd, self.bulk = open_hidraw(0xFF68), None

    def close(self):
        os.close(self.fd)
        if self.bulk is not None:
            os.close(self.bulk)

    @staticmethod
    def send(fd, packet, reply, timeout=0.5, tries=3):
        """Send one packet and return the answer whose op is `reply`."""
        while select.select([fd], [], [], 0)[0]:
            os.read(fd, 8192)
        for _ in range(tries):
            os.write(fd, b"\0" + packet)
            end = time.monotonic() + timeout
            while select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                r = os.read(fd, 8192)
                if r[:2] == bytes([0x55, reply]):
                    return r
        sys.exit(f"the keyboard did not answer command {packet[1]:02x} (unplug and replug the cable, then try again)")

    def command(self, op, data):
        """Send data in as many packets as it needs; returns the data of the answers."""
        return b"".join(self.send(self.fd, p, op)[8:] for p in web_packets(op, data, self.size))[:len(data)]

    def device_info(self):
        return self.command(0x10, bytes(48))

    def info(self):
        """(vid, pid, firmware version) of the keyboard."""
        b = self.device_info()
        return tuple(int.from_bytes(b[i:i + 2], "little") for i in (4, 6, 8))

    def set_mode(self, mode, rgb=None, brightness=5, speed=3, direction=0):
        """Built-in effect; rgb=None means rainbow."""
        p = bytearray(light_packet(mode, rgb or (255, 0, 0), rgb is None, brightness, speed, direction)[:16])
        p[4] = 0xFF  # the web driver always sends this
        self.command(0x23, bytes(p))

    def sync_time(self):
        self.command(0x34, web_time(time.localtime()))

    def upload_screen(self, blob, progress=lambda i, n: None):
        most = int.from_bytes(self.device_info()[22:24], "little") or MAX_FRAMES
        packets = web_screen_packets(blob, most, self.bulk_size)
        self.bulk = open_hidraw(0xFF67)
        for i, p in enumerate(packets):
            self.send(self.bulk, p, 0x41, timeout=2)
            progress(i + 1, len(packets))

    def live(self, colors):
        """One real-time frame, as the web driver's music page sends it."""
        self.command(0x32, web_live(colors))

    def missing(self, *_):
        sys.exit("per-key colors are not supported on this keyboard's firmware yet")

    set_keys = missing


def web_packets(op, data, size):
    """data cut into packets of `size` bytes for the web-driver firmware."""
    step, out = size - 8, []
    for at in range(0, len(data), step):
        part = data[at:at + step]
        head = bytes([0xAA, op, len(part), at & 0xFF, at >> 8, 0, at + step >= len(data), 0])
        out.append((head + part).ljust(size, b"\0"))
    return out


def web_live(colors):
    """colors: {light_index: (r,g,b)} -> consecutive (key, r, g, b) entries. This firmware counts keys from 0 in rows
    of 16, light_index from 1 in rows of 18. Keys that only some layouts have are not in KEYS: they copy a neighbor."""
    keys = {(i - 1) // 18 * 16 + (i - 1) % 18: rgb for i, rgb in colors.items()}
    # ISO keys left of Enter and right of the left Shift
    for key, near in ((97, "enter"), (98, "lshift")):
        if KEYS[near] in colors:
            keys[key] = colors[KEYS[near]]
    return b"".join(bytes([k, *rgb]) for k, rgb in sorted(keys.items()))


def web_time(t):
    return bytes([0x5A, 1, 0x5A, t.tm_year % 100, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec,
                  (t.tm_wday + 1) % 7]).ljust(24, b"\0")


def web_screen_packets(blob, most, size):
    """screen_blob() output -> packets: at most `most` frames, and no delay after the last one (0 there ends the list)."""
    n = min(blob[0], most)
    data = bytes([n]) + blob[1:n] + b"\0" + b"\xff" * (HEAD - n - 1) + blob[HEAD:HEAD + n * W * H * 2]
    step = size - 8
    total = -(-len(data) // step)
    return [(b"\xaa\x50" + i.to_bytes(2, "little") + total.to_bytes(2, "little") + b"\x50\x06"
             + data[i * step:(i + 1) * step]).ljust(size, b"\0") for i in range(total)]


def dongle_frame(op, data=b""):
    """[op, length, chunk number (always 0 here), up to 28 data bytes, sum of the rest]"""
    p = bytes([op, len(data), 0]) + data.ljust(28, b"\0")
    return p + bytes([sum(p) & 0xFF])


def dongle_time(t):
    """The cable's clock packet cut to 16 bytes, with the end mark moved to the new end."""
    return time_packet(t)[:14] + b"\xaa\x55"


def light_packet(mode, rgb, rainbow, brightness, speed, direction):
    p = bytearray(64)
    p[0] = mode
    if mode:
        p[1:4] = bytes(rgb)
        p[8], p[9], p[10], p[11] = int(rainbow), brightness, speed, direction
    p[14:16] = b"\xaa\x55"
    return bytes(p)


def keys_packet(colors):
    """colors: {light_index: (r,g,b)} -> 576 bytes (144 slots of index,r,g,b) ending in aa 55."""
    p = bytearray(0x240)
    for idx, (r, g, b) in colors.items():
        p[idx * 4:idx * 4 + 4] = bytes([idx, r, g, b])
    p[0x23E:0x240] = b"\xaa\x55"
    return bytes(p)


def live_packet(colors):
    """colors: {light_index: (r,g,b)} -> 512 bytes of consecutive (index, r, g, b) entries, at most 128."""
    return b"".join(bytes([i, *rgb]) for i, rgb in sorted(colors.items())[:128]).ljust(512, b"\0")


def key_rows():
    """[[light_index, ...] per row], top to bottom, left to right."""
    rows, row = [], []
    for name, idx in KEYS.items():
        row.append(idx)
        if name in ROW_ENDS:
            rows.append(row)
            row = []
    return rows


def key_grid():
    """light_index -> (x, y): position 0..1 in its row (left->right) and row 0..1 (top->bottom)."""
    # ponytail: rank in the row, not physical position (space counts as one key); use key widths if it looks off
    rows = key_rows()
    return {idx: (i / (len(r) - 1), j / (len(rows) - 1)) for j, r in enumerate(rows) for i, idx in enumerate(r)}


def key_cells():
    """light_index -> (row, column) in the 6 x 15 matrix of AJAZZ's own music effects (ISO layout, with its gaps)."""
    gaps, cells = {KEYS["z"], KEYS["space"], KEYS["ralt"]}, {}
    for j, row in enumerate(key_rows()):
        col = 0
        for idx in row:
            col += 2 * (idx in gaps)
            cells[idx] = j, col
            col += 1
    return cells


def grad(t, colors=None):
    """t 0..1 -> rgb. colors: None = green->yellow->red, "rainbow", "reversed" (rainbow) or a (from_rgb, to_rgb) pair."""
    if colors == "reversed":
        t, colors = 1 - t, "rainbow"
    if colors == "rainbow":
        return tuple(int(255 * c) for c in colorsys.hsv_to_rgb(0.8 * t, 1, 1))
    if colors:
        (r1, g1, b1), (r2, g2, b2) = colors
        return int(r1 + (r2 - r1) * t), int(g1 + (g2 - g1) * t), int(b1 + (b2 - b1) * t)
    return min(255, int(510 * t)), min(255, int(510 * (1 - t))), 0


def hue(degrees):
    return tuple(int(255 * c) for c in colorsys.hsv_to_rgb(degrees / 360 % 1, 1, 1))


STYLES = ("meter", "center", "spectrum", "pulse", "bars", "rings")  # bars, rings: AJAZZ's own, see docs/PROTOCOL.md
MOVING = ("wheel", "cycle")  # colors that turn with time
BANDS = 16    # spectrum columns
FRAME = 1 / 40  # seconds per music frame at best; the 0xff13 firmware needs ~60 ms
TILT = 0.15   # spectrum: boost per band so treble isn't always lower than bass (music falls ~3 dB/octave)


def render(style, grid, colors, level=0.0, bands=(), pulse=(0.0, 0.0), vendor=None):
    """One music frame {light_index: rgb}. level 0..1; bands: BANDS values 0..1; pulse: (strength 0..1, color t);
    vendor: the VendorMusic that bars, rings and the moving colors come from."""
    if style == "rings":
        return {i: vendor.ring_color(*cell) for i, cell in vendor.cells.items()}
    k, t = pulse
    out = {}
    for i, (x, y) in grid.items():
        if style == "bars":
            row, col = vendor.cells[i]
            h, lit = 1 - y, vendor.heights[col * 17] > BAR_ROWS[row]
        elif style == "pulse":
            h, lit = t, True
        elif style == "spectrum":  # column = band (bass left), rows fill from the bottom
            h = 1 - y
            lit = bands[round(x * (len(bands) - 1))] > h * 0.9 + 0.05
        else:  # meter fills left->right, center fills outwards
            h = abs(x - 0.5) * 2 if style == "center" else x
            lit = h < level
        if not lit:
            out[i] = 0, 0, 0
            continue
        if colors in MOVING:
            c = vendor.moving_color(colors, *vendor.cells[i])
        elif style == "bars" and colors is None:
            c = ((255, 0, 0), (255, 255, 0), (0, 255, 0))[int(h * 2.9)]
        elif style == "bars" and colors in ("rainbow", "reversed"):
            c = hue(300 * (h if colors == "rainbow" else 1 - h))
        else:
            c = grad(h, colors)
        out[i] = tuple(int(v * k) for v in c) if style == "pulse" else c
    return out


BAR_ROWS = [(57 - 10 * row) / 64 for row in range(6)]  # a key lights when its bar is higher than this


class VendorMusic:
    """AJAZZ's own music effects, written from the behavior of its Windows program (MusicPlug.exe) and compared with
    its output. State advances in ticks of TICK seconds; feed it 16-bit mono samples at RATE."""
    TICK, RATE = 1 / 64, 44100
    PACKET, USED = 441, 222  # it only listens to the first half of every 10 ms, which gives the bars their lively treble
    CENTER = 2, 7            # row, column where the rings start
    QUIET, LOUD, BOOST = 0.1, 0.2, 80  # not AJAZZ's: music whose loudest rms is under QUIET is raised towards LOUD

    def __init__(self):
        try:
            import numpy as np
        except ImportError:
            sys.exit("the bars and rings styles and the wheel and cycle colors need numpy "
                     "(Fedora: python3-numpy, Debian/Ubuntu: python3-numpy)")
        self.np, self.cells = np, key_cells()
        self.heights = np.zeros(256)  # bar heights 0..1, low to high notes; 17 per key column
        self.window = np.ones(512)
        self.window[:256] = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(256) / 256)
        self.farthest = max(self.distance(r, c) for r in range(6) for c in range(15))
        self.count = math.ceil(self.farthest)
        self.reach = self.wave = self.base = self.turn = 0  # rings lit now; ring colors 0..1 twice; moving colors in ticks
        self.owed = 0.0
        self.peak = 0.0  # loudest recent rms

    def distance(self, row, col):
        return math.hypot(row - self.CENTER[0], col - self.CENTER[1])

    def hear(self, pcm, end):
        """The newest 512 samples it would hold once `end` samples have been played; pcm ends at sample len(pcm)."""
        end -= end % self.PACKET
        return self.np.concatenate([pcm[end - self.PACKET * n:][:self.USED] for n in (3, 2, 1)])[-512:]

    def advance(self, seconds, pcm, played, gain):
        """Run the ticks that fit in `seconds`. pcm: at least 4096 samples (int16), the last one being number `played`."""
        self.owed = min(self.owed + seconds / self.TICK, 4)
        x = pcm / 32768
        skew = played % self.PACKET - len(x) % self.PACKET  # so packets keep their place as the audio moves on
        x = x[-skew % self.PACKET:]
        self.peak = max(math.sqrt((x ** 2).mean()), self.peak * 0.5 ** (seconds / 20))
        peak = max(self.peak, 1e-9)
        gain *= max(1, min(self.BOOST, self.LOUD / peak, (self.QUIET / peak) ** 2))  # the square fades the boost in
        while self.owed >= 1:
            self.owed -= 1
            self.tick(self.hear(x, len(x) - int(int(self.owed) * self.TICK * self.RATE)), gain)

    def tick(self, heard, gain):
        np = self.np
        sound = np.repeat(heard.reshape(-1, 2).mean(1), 2) * 1200 * gain
        self.turn += 1
        loud = int(abs(sound[256]))
        if loud:  # the ring colors stand still in silence and start again at 0
            self.wave = self.wave + 0.03 if self.wave + 0.03 < 1 else 0
            self.base = self.base + 0.005 if self.base + 0.005 < 1 else 0
        share = max(2, loud * 11 / 256) / 11 if loud else 0
        self.reach = max(2, min(self.count, int(self.count * share))) if loud else 0

        f = np.fft.rfft(sound * self.window) / 512
        real, imag = f[:64].real, f[:64].imag
        real[0], imag[0] = f[1].real, f[256].real
        lift = 0.04 + np.arange(128) / 512  # treble is weaker in music
        size = np.hypot(real * lift[::2], imag * lift[1::2])
        new = np.minimum(1, 0.5 * np.log10(np.maximum(1.1 * size, 1e-9)) + 0.9 * size)
        h = np.maximum(self.heights[::4] * 0.8, np.maximum(new, 0)).repeat(4).tolist()  # jump up, fall slowly
        for i in range(8):  # smooth in place, first from both ends, then left to right
            h[i], h[255 - i] = sum(h[:9 + i]) / (9 + i), sum(h[247 - i:]) / (9 + i)
        total = sum(h[:17])
        for i in range(8, 248):
            mean = total / 17
            total += mean - h[i]
            h[i] = mean
            if i < 247:
                total += h[i + 9] - h[i - 8]
        self.heights = np.array(h)

    def ring_color(self, row, col):
        if not self.reach:
            return 0, 0, 0
        if (row, col) == self.CENTER:
            return hue(int(360 * self.base))
        ring = int(self.distance(row, col) / self.farthest * (self.count - 0.01))
        return hue(int(360 * ((self.wave - ring / self.count) % 1 + self.base))) if ring < self.reach else (0, 0, 0)

    def moving_color(self, colors, row, col):
        angle = math.degrees(math.atan2(10 * row - 25, 17 * col - 128)) if colors == "wheel" else 0
        return hue(angle + 5 * self.turn)


def rms(pcm):
    """Loudness 0..1 of signed 16-bit little-endian mono samples."""
    a = array.array("h", pcm[len(pcm) % 2:])
    return (sum(v * v for v in a) / len(a)) ** 0.5 / 32768 if a else 0.0


def spectrum(pcm, n=BANDS, rate=44100):
    """Log-spaced band levels (40 Hz..16 kHz, natural-log magnitude) of s16le mono samples."""
    try:
        import numpy as np
    except ImportError:
        sys.exit("the spectrum style needs numpy (Fedora: python3-numpy, Debian/Ubuntu: python3-numpy)")
    a = np.frombuffer(pcm[len(pcm) % 2:], "<i2").astype(float)
    mag = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    freqs = np.fft.rfftfreq(len(a), 1 / rate)
    edges = np.geomspace(40, 16000, n + 1)
    return [float(np.log1p(mag[(freqs >= lo) & (freqs < hi)].mean())) if ((freqs >= lo) & (freqs < hi)).any()
            else 0.0 for lo, hi in zip(edges, edges[1:])]


def music(kb, opts=lambda: {}, stop=lambda: False):
    """Light the keys from whatever the system is playing until stop() is true.
    opts() is read every frame: dict(style=STYLES item, gain=sensitivity, colors=see grad)."""
    try:
        rec = subprocess.Popen(["parec", "--device=@DEFAULT_MONITOR@", "--format=s16le", "--rate=44100",
                                "--channels=1", "--latency-msec=20", "--raw"], stdout=subprocess.PIPE)
    except FileNotFoundError:
        sys.exit("music needs parec (Fedora: pulseaudio-utils, Debian/Ubuntu: pulseaudio-utils)")
    fd, buf, grid = rec.stdout.fileno(), b"", key_grid()
    peak, shown, bpeak, bshown = 0.0, 0.0, 1.0, [0.0] * BANDS
    vendor, played = None, 0
    avg, k, t, last_beat, last = 0.0, 0.0, 0.0, 0.0, time.monotonic() - FRAME
    os.set_blocking(fd, False)
    try:
        while not stop():
            start = time.monotonic()
            steps, last = (start - last) / 0.06, start  # smoothing is per 60 ms, whatever the frame rate
            fade = kb.FADE ** steps
            o = opts()
            style, gain, colors = o.get("style", "meter"), o.get("gain", 1.0), o.get("colors")
            try:
                chunk = os.read(fd, 65536)
                if not chunk:
                    sys.exit("parec stopped (no audio server?)")
                played += len(chunk)
                buf = (buf + chunk)[-8192:]  # newest ~93 ms; older audio is already stale
            except BlockingIOError:
                pass
            level = rms(buf[-2048:])
            peak = max(level, peak * 0.995 ** steps, 0.001)  # auto gain: follows the loudest recent moment
            shown = max(min(1.0, level / peak * gain), shown * fade)  # fast attack, smooth fall
            if shown < 0.03:  # else the first key stays lit long after the music stops
                shown = 0.0
            if style == "spectrum" and len(buf) >= 4096:
                raw = [v + TILT * i for i, v in enumerate(spectrum(buf))]
                bpeak = max(max(raw), bpeak * 0.995 ** steps, 1.0)
                # show the top 4*gain log units (~35 dB at gain 1) under the recent peak
                bshown = [max(min(1.0, max(0.0, 1 - (bpeak - v) / (4 * gain))), s * fade) for v, s in zip(raw, bshown)]
            now = time.monotonic()
            if level * gain > avg * 1.5 and level > peak * 0.03 and now - last_beat > 0.15:  # beat: jump above the average
                k, t, last_beat = 1.0, (t + 0.37) % 1, now
            else:
                k *= fade
            avg += (level - avg) * (1 - 0.9 ** steps)
            if style in ("bars", "rings") or colors in MOVING:
                vendor = vendor or VendorMusic()
                whole = buf[:len(buf) - played % 2].rjust(8192, b"\0")
                vendor.advance(steps * 0.06, vendor.np.frombuffer(whole[len(whole) % 2:], "<i2"), played // 2, gain)
            kb.live(render(style, grid, colors, shown, bshown, (k, t), vendor))
            time.sleep(max(0, start + FRAME - time.monotonic()))  # the web-driver firmware takes ~12 ms
    finally:
        rec.terminate()


def time_packet(t, slot=1):
    p = bytearray(64)
    p[1], p[2] = slot, 0x5A
    p[3:9] = bytes([t.tm_year % 2000, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec])
    p[10] = (t.tm_wday + 1) % 7  # Windows wDayOfWeek: Sunday=0
    p[62:64] = b"\xaa\x55"
    return bytes(p)


def rgb565(img):
    """Pillow RGB image (W x H) -> little-endian RGB565 bytes, like mui.dll GetImageRGB565Data."""
    out, px = bytearray(), img.tobytes()
    for i in range(0, len(px), 3):
        r, g, b = px[i:i + 3]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        out += bytes([v & 0xFF, v >> 8])
    return out


def screen_blob(frames):
    """frames: [(rgb565_bytes, delay_ms)] -> header + frames, padded with 0xff to 4 KiB chunks."""
    frames = frames[:MAX_FRAMES]
    head = bytearray(b"\xff" * HEAD)
    head[0] = len(frames)
    for i, (_, ms) in enumerate(frames):
        head[1 + i] = min(255, max(1, ms // 2))  # unit is 2 ms
    blob = head + b"".join(f for f, _ in frames)
    return bytes(blob + b"\xff" * (-len(blob) % CHUNK))


def open_webm(path, fit):
    """Decode Telegram VP9 with alpha and frame delays intact, using the host's FFmpeg."""
    import io, tempfile
    from PIL import Image
    env = os.environ.copy()
    if getattr(sys, "frozen", False):  # keep PyInstaller's bundled libraries out of system ffmpeg
        env["LD_LIBRARY_PATH"] = env.get("LD_LIBRARY_PATH_ORIG", "")
    crop = "crop='min(iw,ih)':ow:exact=1," if fit == "crop" else ""
    scale = f"scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos"
    # The APNG muxer needs a seekable file to write the final frame count.
    with tempfile.NamedTemporaryFile(suffix=".apng") as out:
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
               "-f", "webm", "-c:v", "libvpx-vp9", "-max_pixels", str(4096 * 4096), "-i", os.path.abspath(path),
               "-map", "0:v:0", "-frames:v", str(MAX_FRAMES + 1), "-vf", crop + scale + ",format=rgba",
               "-compression_level", "0", "-y", out.name]
        try:
            subprocess.run(cmd, env=env, check=True, timeout=15, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise OSError("WebM needs ffmpeg with libvpx-vp9 support") from None
        except subprocess.TimeoutExpired:
            raise OSError("WebM decoding timed out") from None
        except subprocess.CalledProcessError as e:
            detail = e.stderr.decode(errors="replace").strip().split("\n")[0]
            raise OSError(f"Can't decode VP9 WebM: {detail}") from None
        return Image.open(io.BytesIO(out.read()))


def load_frames(path, fit, background=(0, 0, 0)):
    """Keep one extra frame so the GUI can warn about truncation without decoding a whole movie."""
    from itertools import islice
    from PIL import Image, ImageOps, ImageSequence
    webm = os.fspath(path).lower().endswith(".webm")
    frames = []
    elapsed = ticks = 0
    with (open_webm(path, fit) if webm else Image.open(path)) as im:
        for fr in islice(ImageSequence.Iterator(im), MAX_FRAMES + 1):
            if webm:
                f = Image.new("RGB", fr.size, background)
                f.paste(fr, mask=fr.getchannel("A"))
            else:
                f = fr.convert("RGB")
            f = ImageOps.fit(f, (W, H)) if fit == "crop" else ImageOps.pad(f, (W, H), color=background)
            # Rounding cumulative timestamps avoids drift at 24 fps on the 2 ms clock.
            elapsed += fr.info.get("duration", 100) or 100
            end = round(elapsed / 2)
            frames.append((rgb565(f), 2 * (end - ticks)))
            ticks = end
    return frames


def hexrgb(s):
    s = s.lstrip("#")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def palette(s):
    """--colors value -> render() colors: classic -> None, a name, or RRGGBB-RRGGBB -> pair of rgb."""
    if s in ("classic", "rainbow", "reversed", *MOVING):
        return None if s == "classic" else s
    try:
        c1, c2 = s.split("-")
        return hexrgb(c1), hexrgb(c2)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r}: use classic, rainbow, reversed, wheel, cycle or RRGGBB-RRGGBB")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mode", help="built-in lighting effect")
    m.add_argument("mode", help="name or number: " + ", ".join(f"{i}={n}" for i, (n, _) in MODES.items()))
    m.add_argument("-c", "--color", type=hexrgb, help="RRGGBB (turns rainbow off)")
    m.add_argument("-b", "--brightness", type=int, default=5, choices=range(6))
    m.add_argument("-s", "--speed", type=int, default=3, choices=range(6))
    m.add_argument("-d", "--direction", type=int, default=0, choices=(0, 1),
                   help="0 = left->right / down, 1 = right->left / up (effects that move)")
    k = sub.add_parser("keys", help="per-key static colors, e.g.: keys --all 000020 w=ff0000 a=ff0000")
    k.add_argument("assign", nargs="*", help="key=RRGGBB (names: --list)")
    k.add_argument("--all", type=hexrgb, help="base color for every key")
    k.add_argument("-b", "--brightness", type=int, default=5, choices=range(6))
    k.add_argument("--list", action="store_true", help="print key names")
    s = sub.add_parser("screen", help="upload an image, animated GIF or Telegram WebM to the 128x128 screen")
    s.add_argument("image")
    s.add_argument("--fit", choices=["crop", "pad"], default="crop")
    sub.add_parser("time", help="sync the screen clock to this PC")
    mu = sub.add_parser("music", help="level meter of the system audio on the keys, until Ctrl-C")
    mu.add_argument("-g", "--gain", type=float, default=1.0, help="sensitivity (default 1.0)")
    mu.add_argument("--style", choices=STYLES, default="meter",
                    help="meter: fills left->right, center: fills outwards, spectrum: equalizer (needs numpy), "
                         "pulse: whole keyboard flashes on beats, "
                         "bars and rings: as in AJAZZ's Windows program (need numpy)")
    mu.add_argument("--colors", type=palette, default="classic",
                    help="classic (green->yellow->red), rainbow, reversed (rainbow), wheel or cycle (they move, need numpy), "
                         "or two colors RRGGBB-RRGGBB; rings has its own")
    sub.add_parser("info", help="show how the keyboard is connected and its firmware version")
    sub.add_parser("setup", help="allow your user to open the keyboard (installs a udev rule, asks for your password)")
    sub.add_parser("selftest", help="check packet builders (no keyboard needed)")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "setup":
        setup()
        return print(f"Installed {RULE_PATH}. If access is still denied, unplug and replug the keyboard.")
    if a.cmd == "keys" and a.list:
        return print(" ".join(KEYS))

    kb = connect()
    if a.cmd in kb.MISSING:
        kb.missing()
    if a.cmd == "info":
        vid, pid, fw = kb.info()
        print(f"connection: {kb.NAME}\n"
              f"keyboard:   {vid:04x}:{pid:04x}, firmware {fw >> 8:x}.{fw & 0xFF:02x}")
    elif a.cmd == "mode":
        mode = MODE_BY_NAME.get(a.mode.lower()) if not a.mode.isdigit() else int(a.mode)
        if mode not in MODES:
            sys.exit(f"unknown mode {a.mode}")
        kb.set_mode(mode, a.color, a.brightness, a.speed, a.direction)
    elif a.cmd == "keys":
        colors = {i: a.all or (0, 0, 0) for i in KEYS.values()}
        for kv in a.assign:
            name, _, col = kv.partition("=")
            if name.lower() not in KEYS:
                sys.exit(f"unknown key {name} (see --list)")
            colors[KEYS[name.lower()]] = hexrgb(col)
        kb.set_keys(colors, a.brightness)
    elif a.cmd == "screen":
        try:
            frames = load_frames(a.image, a.fit)
        except OSError as e:
            sys.exit(str(e))
        kb.upload_screen(screen_blob(frames),
                         lambda i, n: print(f"\r{100 * i // n}%", end="", flush=True))
        print()
    elif a.cmd == "time":
        kb.sync_time()
    elif a.cmd == "music":
        try:
            music(kb, lambda: dict(style=a.style, gain=a.gain, colors=a.colors))
        except KeyboardInterrupt:
            pass  # the keyboard goes back to its saved effect by itself


def selftest():
    p = light_packet(1, (0x11, 0x22, 0x33), False, 5, 3, 2)
    assert p[:4] == b"\x01\x11\x22\x33" and p[8:12] == b"\x00\x05\x03\x02" and p[14:16] == b"\xaa\x55"
    assert light_packet(0, (1, 2, 3), True, 5, 3, 0)[:12] == bytes(12)
    k = keys_packet({1: (255, 0, 0), 121: (0, 0, 255)})
    assert len(k) == 576 and k[4:8] == b"\x01\xff\x00\x00" and k[484:488] == b"\x79\x00\x00\xff" and k[-2:] == b"\xaa\x55"
    t = time_packet(time.struct_time((2026, 10, 14, 21, 5, 9, 2, 287, 0)))
    assert t[1:9] == bytes([1, 0x5A, 26, 10, 14, 21, 5, 9]) and t[10] == 3 and t[62:] == b"\xaa\x55"
    from PIL import Image
    assert rgb565(Image.new("RGB", (1, 1), (255, 0, 0))) == b"\x00\xf8"
    assert rgb565(Image.new("RGB", (1, 1), (0, 0, 255))) == b"\x1f\x00"
    b = screen_blob([(b"\0" * W * H * 2, 100)] * 2)
    assert len(b) == 69632 and b[0] == 2 and b[1:3] == b"\x32\x32" and b[3] == 0xFF and b[-1] == 0xFF
    if shutil.which("ffmpeg") and b"libvpx-vp9" in subprocess.run(
            ["ffmpeg", "-encoders"], capture_output=True).stdout:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "transparent sticker.WEBM")
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=red@0:size=32x16:rate=24,format=yuva420p", "-frames:v", "6",
                            "-c:v", "libvpx-vp9", path], check=True)
            frames = load_frames(path, "pad", (0, 0, 255))
            assert len(frames) == 6 and sum(ms for _, ms in frames) == 250
            assert all(data == b"\x1f\x00" * (W * H) for data, _ in frames)
    assert ioc(0x06, 65) == 0xC0414806
    rules = os.path.join(os.path.dirname(os.path.realpath(__file__)), "70-ak820.rules")
    assert not os.path.exists(rules) or open(rules).read() == UDEV_RULE
    lp = live_packet({2: (4, 5, 6), 1: (1, 2, 3)})
    assert len(lp) == 512 and lp[:8] == b"\x01\x01\x02\x03\x02\x04\x05\x06" and lp[8:] == bytes(504)
    grid = key_grid()
    assert len(grid) == len(KEYS) and grid[KEYS["esc"]] == (0, 0) and grid[KEYS["right"]] == (1, 1)
    assert grad(0) == (0, 255, 0) and grad(1) == (255, 0, 0) and grad(0.5, ((0, 0, 0), (200, 100, 50))) == (100, 50, 25)
    assert grad(0, "rainbow") == (255, 0, 0)
    assert palette("classic") is None and palette("rainbow") == "rainbow"
    assert palette("ff0080-00ffff") == ((255, 0, 128), (0, 255, 255))
    for bad in ("red", "ff0000", "ff0000-00ff", "zzzzzz-000000"):
        try:
            palette(bad)
            raise AssertionError(bad)
        except argparse.ArgumentTypeError:
            pass
    off = (0, 0, 0)
    assert all(c == off for st in ("meter", "center") for c in render(st, grid, None, 0).values())
    m = render("meter", grid, None, 1.01)
    assert m[KEYS["esc"]] == (0, 255, 0) and m[KEYS["delete"]] == (255, 0, 0)
    c = render("center", grid, None, 0.3)
    assert c[KEYS["esc"]] == off and c[KEYS["delete"]] == off and c[KEYS["t"]] != off
    sp = render("spectrum", grid, None, bands=[1.0] + [0.0] * (BANDS - 1))
    assert sp[KEYS["lctrl"]] != off and sp[KEYS["esc"]] != off and sp[KEYS["right"]] == off
    assert all(v == (0, 127, 0) for v in render("pulse", grid, None, pulse=(0.5, 0)).values())
    import math
    try:
        import numpy  # optional dependency, only the spectrum style uses it
    except ImportError:
        numpy = None
    if numpy:
        tone = array.array("h", (int(20000 * math.sin(2 * math.pi * 1000 * n / 44100)) for n in range(4096))).tobytes()
        b = spectrum(tone)
        assert len(b) == BANDS and b.index(max(b)) == next(i for i in range(BANDS) if 40 * 400 ** ((i + 1) / BANDS) > 1000)
    assert rms(b"") == 0 and abs(rms(array.array("h", [32767, -32767]).tobytes()) - 1) < 0.001
    cells = key_cells()
    assert len(set(cells.values())) == len(KEYS) and max(cells.values()) == (5, 13)
    assert [cells[KEYS[k]] for k in ("esc", "home", "z", "up", "space")] == [(0, 0), (1, 14), (4, 3), (4, 14), (5, 5)]
    if numpy:
        selftest_vendor(numpy, grid)
    selftest_volume()
    selftest_dongle()
    selftest_web()
    print("selftest ok")


def selftest_volume():
    """The same beat, loud and 30 dB lower, lights the keys the same."""
    from types import SimpleNamespace as NS

    class Clock:
        now = 0.0
        monotonic = classmethod(lambda c: c.now)
        sleep = classmethod(lambda c, s: setattr(c, "now", c.now + s + 0.001))

    def light(style, amp):
        def read(fd, size):  # 0.1 s of a 200 Hz tone every 0.5 s, silence between
            at = [Clock.now + i / 44100 for i in range(1470)]
            return array.array("h", (int(amp * math.sin(400 * math.pi * t) * (t % 0.5 < 0.1)) for t in at)).tobytes()
        frames, Clock.now = [], 0.0
        g = globals()
        real = {k: g[k] for k in ("os", "time", "subprocess")}
        g.update(os=NS(read=read, set_blocking=lambda *a: None), time=Clock, subprocess=NS(
            PIPE=0, Popen=lambda *a, **k: NS(stdout=NS(fileno=lambda: 0), terminate=lambda: None)))
        try:
            music(NS(FADE=0.6, live=lambda c: frames.append(sum(map(sum, c.values())))),
                  lambda: dict(style=style), lambda: Clock.now > 3)
        finally:
            g.update(real)
        return sum(frames) / len(frames)
    for style in ("meter", "center", "pulse"):
        loud, low = light(style, 12000), light(style, 380)
        assert loud > 1000 and abs(low / loud - 1) < 0.1, (style, loud, low)


def selftest_vendor(np, grid):
    """Bars and rings against what AJAZZ's Windows program computes for the same sound."""
    off = (0, 0, 0)
    v = VendorMusic()
    for _ in range(3):
        v.tick(0.05 * np.sin(2 * np.pi * 2000 * np.arange(512) / v.RATE), 1)
    theirs = [0, 0, 0, 0, 0.0109, 0.3284, 0.5749, 0.1194, 0.0175, 0.0022, 0.0002, 0, 0, 0, 0]  # bar height per key column
    assert np.abs(v.heights[::17][:15] - theirs).max() < 1e-4, v.heights[::17]
    bars = render("bars", grid, None, vendor=v)
    assert bars[KEYS["v"]] == (255, 0, 0) and bars[KEYS["6"]] == off == bars[KEYS["lctrl"]]  # low rows are red
    assert v.moving_color("cycle", 0, 0) == v.moving_color("cycle", 5, 13) == hue(5 * v.turn)

    v.tick(np.full(512, 0.1), 1)
    rings = render("rings", grid, None, vendor=v)
    assert v.reach == 3 and rings[KEYS["y"]] != off and rings[KEYS["esc"]] == off  # y is next to the center
    v, waves = VendorMusic(), []
    for level in [0.1] * 34 + [0] * 3:
        v.tick(np.full(512, level), 1)
        waves.append(v.wave)
    assert waves.count(0) == 4 and waves[-4:] == [0] * 4  # starts again at 0, and stands still in silence

    # the same audio gives the same bars however it is cut into frames, and silence turns everything off
    t = (6000 * np.sin(2 * np.pi * 300 * np.arange(44100) / 44100)).astype("<i2")
    a, b = VendorMusic(), VendorMusic()
    for n in range(8192, 40000, 1378):  # two ticks at a time
        a.advance(2 * a.TICK, t[n - 4096:n], n, 1)
        b.advance(b.TICK, t[n - 4096 - 689:n - 689], n - 689, 1)
        b.advance(b.TICK, t[n - 4096:n], n, 1)
    assert np.abs(a.heights - b.heights).max() < 0.15 and a.heights.max() > 0.5
    # quiet music is raised to the same level, however quiet it is
    low, normal = VendorMusic(), VendorMusic()
    for n in range(8192, 20000, 689):
        low.advance(low.TICK, t[n - 4096:n] // 30, n, 1)
        normal.advance(normal.TICK, t[n - 4096:n] // 4, n, 1)
    assert low.heights.max() > 0.5 and np.abs(low.heights - normal.heights).max() < 0.15
    for _ in range(64):
        a.advance(a.TICK, np.zeros(4096, "<i2"), 0, 1)
    assert not any(any(c) for st in ("bars", "rings") for c in render(st, grid, None, vendor=a).values())


def selftest_web():
    """The other firmware (same USB ids): picked by its interfaces, packets as AJAZZ's web driver builds them."""
    import socket, threading
    global interfaces
    # descriptors of a real 0c45:8009 (firmware 1.14)
    assert parse_descriptor(bytes.fromhex("0668ff0961a1010962150026ff009540750881020963150026ff0096001075089102c0")) == (0xFF68, 4096)
    assert parse_descriptor(bytes.fromhex("0613ff0901a101150026ff007508954009028102090391020a00ffb102c0")) == (0xFF13, 64)

    p = web_packets(0x23, light_packet(1, (1, 2, 3), False, 5, 3, 0)[:16], 64)
    assert len(p) == 1 and p[0][:12] == b"\xaa\x23\x10\0\0\0\x01\0\x01\x01\x02\x03" and len(p[0]) == 64
    assert [x[:8] for x in web_packets(0x10, bytes(48), 32)] == [
        b"\xaa\x10\x18\0\0\0\0\0", b"\xaa\x10\x18\x18\0\0\x01\0"]
    t = web_time(time.struct_time((2026, 12, 26, 17, 19, 54, 5, 360, 0)))
    assert t[:10] == bytes([0x5A, 1, 0x5A, 26, 12, 26, 17, 19, 54, 6]) and len(t) == 24
    blob = screen_blob([(bytes([i]) * W * H * 2, 100) for i in range(3)])
    s = web_screen_packets(blob, 2, 4104)  # the keyboard says it holds 2 frames
    assert len(s) == 17 and s[0][:12] == b"\xaa\x50\0\0\x11\0\x50\x06\x02\x32\0\xff" and s[16][2] == 16
    pixels = b"".join(x[8:] for x in s)[HEAD:]
    assert pixels[:W * H * 4] == b"\0" * W * H * 2 + b"\x01" * W * H * 2 and not any(pixels[W * H * 4:])

    real, plugged = interfaces, {}
    interfaces = lambda ids: plugged.get(min(ids)[1], {})
    try:
        assert connection() is None
        for pages, want in (((0xFF13, 0xFF68), "cable"), ((0xFF67, 0xFF68), "web"), ((0xFF68,), None)):
            plugged[0x8009] = {pg: ("/dev/null", 64) for pg in pages}
            assert connection() == want, pages
        try:
            Kbd()
            raise AssertionError("expected an error")
        except SystemExit as e:
            assert "no interface ff13, it has: ff68" in str(e), e
        plugged.clear()
        plugged[0xFDFD] = {0xFF60: ("/dev/null", 32)}
        assert connection() == "dongle"
    finally:
        interfaces = real

    ours, theirs = zip(*(socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET) for _ in range(2)))
    kb = WebKbd.__new__(WebKbd)
    kb.size, kb.bulk_size, kb.fd, kb.bulk = 64, 4104, os.dup(ours[0].fileno()), None
    info = bytes(4) + bytes.fromhex("450c0a801601") + bytes(12) + b"\x02\0" + bytes(24)
    seen = []

    def keyboard(sock, op, answers):
        for a in answers:
            seen.append(sock.recv(8192)[1:])
            sock.send(b"\x55\x99" + bytes(62))  # an unrelated event must not count as the answer
            sock.send((bytes([0x55, op]) + bytes(6) + a).ljust(64, b"\0"))

    def during(call, *args):
        t = threading.Thread(target=keyboard, args=args)
        t.start()
        out = call()
        t.join()
        return out
    assert during(kb.info, theirs[0], 0x10, [info]) == (0x0C45, 0x800A, 0x0116)
    during(lambda: kb.set_mode(1, (255, 0, 0)), theirs[0], 0x23, [b""])
    assert seen[-1][8:24] == bytes.fromhex("01ff0000ff0000000005030000 00aa55".replace(" ", "")), seen[-1][:24].hex(" ")
    bulk = os.dup(ours[1].fileno())
    real_open = globals()["open_hidraw"]
    globals()["open_hidraw"] = lambda page: bulk
    try:
        up = threading.Thread(target=keyboard, args=(theirs[1], 0x41, [b""] * 9))
        up.start()
        steps = []
        during(lambda: kb.upload_screen(screen_blob([(bytes(W * H * 2), 100)]), lambda i, n: steps.append((i, n))),
               theirs[0], 0x10, [info])
        up.join()
        assert steps == [(i, 9) for i in range(1, 10)]
    finally:
        globals()["open_hidraw"] = real_open
    grid = key_grid()
    data = web_live({i: (i, 0, 0) for i in grid})
    keys = dict(zip(data[::4], data[1::4]))
    assert len(data) == 4 * (len(grid) + 2)
    for name, key in dict(esc=0, delete=106, grave=16, backspace=92, tab=32, a=49, enter=76, lshift=64, up=90,
                          space=83, right=91).items():  # numbers from the web driver's layout of the 0c45:800a
        assert keys[key] == KEYS[name], name
    assert keys[97] == KEYS["enter"] and keys[98] == KEYS["lshift"]
    seen.clear()
    during(lambda: kb.live({i: (1, 2, 3) for i in grid}), theirs[0], 0x32, [b""] * 6)
    assert [p[:8] for p in seen] == [bytes([0xAA, 0x32, n, at & 0xFF, at >> 8, 0, at == 280, 0])
                                     for at, n in zip(range(0, 281, 56), [56] * 5 + [len(data) - 280])]
    try:
        kb.set_keys({})
        raise AssertionError("expected an error")
    except SystemExit as e:
        assert "firmware" in str(e)
    kb.close()
    for sock in ours + theirs:
        sock.close()


def selftest_dongle():
    """The dongle's frames and replies, captured from an AK820 Pro (firmware 1.14, dongle 1.38)."""
    import socket
    red = dongle_frame(0x05, light_packet(1, (255, 0, 0), False, 5, 3, 0)[:16])
    assert red == bytes.fromhex("05100001ff00000000000000050300 0000aa55".replace(" ", "")).ljust(31, b"\0") + b"\x1c"
    clock = dongle_frame(0x0C, dongle_time(time.struct_time((2026, 12, 26, 17, 19, 54, 5, 360, 0))))
    assert clock == bytes.fromhex("0c100000015a1a0c1a111336000600 0000aa55".replace(" ", "")).ljust(31, b"\0") + b"\x16"
    info = bytes.fromhex("0200004030000045 0c09801401ffff".replace(" ", "")).ljust(31, b"\0") + b"\x5f"
    ack = b"\x05\x10".ljust(31, b"\0") + b"\x15"

    here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    d = Dongle(os.dup(here.fileno()))
    old = b"\x02".ljust(31, b"\0") + b"\x02"
    there.send(old)                             # queued before the command: must be dropped, not taken as the reply
    replies = iter([[b"\x05\x10".ljust(32, b"\0")],  # bad checksum -> sent again
                    [dongle_frame(0x20), ack]])        # someone else's reply first, then ours
    seen = []

    def keyboard():
        for answers in replies:
            seen.append(there.recv(64))
            for a in answers:
                there.send(a)
    import threading
    t = threading.Thread(target=keyboard)
    t.start()
    d.set_mode(1, (255, 0, 0))
    t.join()
    assert seen == [b"\0" + red] * 2
    replies = iter([[info]])
    t = threading.Thread(target=keyboard)
    t.start()
    assert d.info() == (0x0C45, 0x8009, 0x0114)
    t.join()
    for call in (d.sync_time, lambda: d.set_keys({}), lambda: d.upload_screen(b""), lambda: d.live({})):
        try:
            call()
            raise AssertionError("expected an error")
        except SystemExit as e:
            assert ("did not answer" if call == d.sync_time else "USB cable") in str(e), e
    d.close()
    here.close()
    there.close()


if __name__ == "__main__":
    main()
