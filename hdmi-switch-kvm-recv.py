#!/usr/bin/env python3
"""hdmi-switch-kvm (receiver side)

Spawned over SSH by hdmi-switch-kvm.py on the sender. Reads 9-byte event
records from stdin and injects them into this machine through /dev/uinput,
using two virtual devices: hdmi-switch-kvm-keyboard and hdmi-switch-kvm-mouse.

Record format (little-endian): <BHHi
  class: 1 = keyboard, 2 = pointer (mouse)
  type, code, value: raw evdev event

When stdin reaches EOF (SSH closed / HDMI came back on the sender) every key
and button still held down is released and the virtual devices are removed.
"""
import signal
import struct
import sys

from evdev import UInput, ecodes

mouse = UInput(
    {
        ecodes.EV_KEY: [
            ecodes.BTN_LEFT,
            ecodes.BTN_RIGHT,
            ecodes.BTN_MIDDLE,
            ecodes.BTN_SIDE,
            ecodes.BTN_EXTRA,
        ],
        ecodes.EV_REL: [
            ecodes.REL_X,
            ecodes.REL_Y,
            ecodes.REL_WHEEL,
            ecodes.REL_HWHEEL,
            ecodes.REL_WHEEL_HI_RES,
            ecodes.REL_HWHEEL_HI_RES,
        ],
    },
    name="hdmi-switch-kvm-mouse",
    bustype=ecodes.BUS_USB,
    vendor=0x1D6B,
    product=0x1001,
)
kbd = UInput(
    {ecodes.EV_KEY: list(range(1, 768))},
    name="hdmi-switch-kvm-keyboard",
    bustype=ecodes.BUS_USB,
    vendor=0x1D6B,
    product=0x1002,
)

pressed = set()


def release_all():
    for cls, code in list(pressed):
        dev = mouse if cls == 2 else kbd
        try:
            dev.write(ecodes.EV_KEY, code, 0)
        except OSError:
            pass
    pressed.clear()
    try:
        mouse.syn()
        kbd.syn()
    except OSError:
        pass


def _term(*_a):
    raise SystemExit(0)


signal.signal(signal.SIGTERM, _term)
signal.signal(signal.SIGHUP, _term)
signal.signal(signal.SIGINT, _term)

inp = sys.stdin.buffer
try:
    while True:
        chunk = inp.read(9)
        if len(chunk) < 9:
            break
        cls, typ, code, val = struct.unpack("<BHHi", chunk)
        dev = mouse if cls == 2 else kbd
        try:
            if typ == ecodes.EV_SYN:
                dev.syn()
            elif typ == ecodes.EV_KEY:
                if val:
                    pressed.add((cls, code))
                else:
                    pressed.discard((cls, code))
                dev.write(typ, code, val)
            elif typ in (ecodes.EV_REL, ecodes.EV_ABS) and cls == 2:
                dev.write(typ, code, val)
        except OSError:
            pass
except (BrokenPipeError, KeyboardInterrupt):
    pass
finally:
    release_all()
    try:
        mouse.close()
        kbd.close()
    except Exception:
        pass
