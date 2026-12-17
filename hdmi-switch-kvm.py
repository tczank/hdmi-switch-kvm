#!/usr/bin/env python3
"""hdmi-switch-kvm (sender side)

Automatic software KVM that follows an HDMI switch.

When the watched DRM connector disconnects (the HDMI switch sent the monitor
to the other machine), grab the physical keyboards/mice via evdev and stream
their events over SSH to the receiver helper, which injects them through
/dev/uinput. When the connector reconnects, release the grabs and stop: the
input devices belong to this machine again.

Works without a display server and without any monitor attached to this
machine while forwarding (no X11/Wayland/portals involved here).

Configuration (environment variables, see config.env.example):
  HDMI_STATUS  path to the DRM connector status file (required)
  REMOTE       ssh destination, e.g. user@host (required)
  SSH_BIN      ssh binary                     (default: /usr/bin/ssh)
  SSH_OPTS     extra ssh options              (default: BatchMode, keepalives)
  REMOTE_CMD   command run on the receiver    (default: python3 "$HOME/.local/bin/hdmi-switch-kvm-recv.py")
  REMOTE_PAUSE_UNIT  optional systemd --user unit on the receiver to stop
                     while forwarding (and start again afterwards), e.g.
                     lan-mouse.service whose edge capture would otherwise
                     grab the injected pointer at the receiver's screen edge
"""
import os
import select
import shlex
import signal
import struct
import subprocess
import sys
import time

import evdev
from evdev import ecodes

HDMI_STATUS = os.environ.get("HDMI_STATUS", "")
REMOTE = os.environ.get("REMOTE", "")
SSH_BIN = os.environ.get("SSH_BIN", "/usr/bin/ssh")
SSH_OPTS = os.environ.get(
    "SSH_OPTS",
    "-o BatchMode=yes -o ConnectTimeout=5 "
    "-o ServerAliveInterval=2 -o ServerAliveCountMax=3",
).split()
REMOTE_CMD = os.environ.get(
    "REMOTE_CMD", 'python3 "$HOME/.local/bin/hdmi-switch-kvm-recv.py"'
)
SSH_CMD = [SSH_BIN, *SSH_OPTS, REMOTE, REMOTE_CMD]
REMOTE_PAUSE_UNIT = os.environ.get("REMOTE_PAUSE_UNIT", "")

EVENT = struct.Struct("<BHHi")  # class (1=keyboard, 2=pointer), type, code, value


def _remote_systemctl_action(action):
    """Run `systemctl --user <action> <REMOTE_PAUSE_UNIT>` on the receiver."""
    cmd = (
        "export XDG_RUNTIME_DIR=/run/user/$(id -u); "
        "export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus; "
        "systemctl --user %s %s" % (action, shlex.quote(REMOTE_PAUSE_UNIT))
    )
    return subprocess.run(
        [SSH_BIN, *SSH_OPTS, REMOTE, cmd],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=15,
    )


def pause_receiver_unit():
    """Stop REMOTE_PAUSE_UNIT on the receiver if it is active.

    Returns True if it was active (so it should be started again later).
    """
    if not REMOTE_PAUSE_UNIT:
        return False
    try:
        active = _remote_systemctl_action("is-active").stdout.strip() == "active"
        if active:
            _remote_systemctl_action("stop")
        return active
    except Exception:
        return False


def resume_receiver_unit():
    if REMOTE_PAUSE_UNIT:
        try:
            _remote_systemctl_action("start")
        except Exception:
            pass


def log(msg):
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def hdmi_status():
    try:
        with open(HDMI_STATUS) as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def classify(dev):
    """Return 1 for keyboards, 2 for pointers (mice), None for anything else."""
    try:
        caps = dev.capabilities()
    except OSError:
        return None
    keys = set(caps.get(ecodes.EV_KEY, []))
    if ecodes.BTN_LEFT in keys:
        return 2
    if ecodes.KEY_A in keys and ecodes.KEY_Z in keys:
        return 1
    return None


def open_devices():
    devs = []
    for path in sorted(evdev.list_devices()):
        try:
            d = evdev.InputDevice(path)
            cls = classify(d)
            if cls is None:
                d.close()
                continue
            d.grab()  # EVIOCGRAB: this machine stops seeing the device while forwarding
            devs.append((d, cls))
        except OSError:
            continue
    return devs


def run_forward():
    # Pause a receiver-side edge-capturing KVM (e.g. lan-mouse) so it does not
    # grab the pointer when the injected cursor reaches a screen edge there.
    unit_was_active = pause_receiver_unit()
    if REMOTE_PAUSE_UNIT and unit_was_active:
        log("paused receiver unit: %s" % REMOTE_PAUSE_UNIT)
    try:
        ssh = subprocess.Popen(
            SSH_CMD,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as e:
        log("ssh failed: %s" % e)
        if unit_was_active:
            resume_receiver_unit()
        return
    devs = open_devices()
    if not devs:
        log("no accessible keyboard/mouse in /dev/input (uaccess ACL missing?)")
        ssh.kill()
        if unit_was_active:
            resume_receiver_unit()
        return
    by_fd = {d.fd: (d, cls) for d, cls in devs}
    stdin = ssh.stdin
    log("forwarding ON: " + ", ".join("%s[%d]" % (d.name, cls) for d, cls in devs))
    try:
        while ssh.poll() is None and hdmi_status() == "disconnected":
            r, _, _ = select.select(list(by_fd), [], [], 0.25)
            for fd in r:
                d, cls = by_fd[fd]
                while True:
                    ev = d.read_one()
                    if ev is None:
                        break
                    if ev.type == ecodes.EV_SYN:
                        stdin.write(EVENT.pack(cls, ev.type, 0, 0))
                    elif ev.type == ecodes.EV_KEY:
                        if cls == 1 and ev.code >= 0x100:
                            continue  # mouse buttons must not go to the keyboard
                        stdin.write(EVENT.pack(cls, ev.type, ev.code, ev.value))
                    elif ev.type in (ecodes.EV_REL, ecodes.EV_ABS) and cls == 2:
                        stdin.write(EVENT.pack(cls, ev.type, ev.code, ev.value))
            try:
                stdin.flush()
            except (BrokenPipeError, OSError):
                break
    except (BrokenPipeError, OSError):
        pass
    finally:
        for d, _ in devs:
            try:
                d.ungrab()
                d.close()
            except OSError:
                pass
        try:
            stdin.close()
        except OSError:
            pass
        try:
            ssh.terminate()
            ssh.wait(timeout=2)
        except Exception:
            try:
                ssh.kill()
            except Exception:
                pass
        if unit_was_active:
            resume_receiver_unit()
            log("resumed receiver unit: %s" % REMOTE_PAUSE_UNIT)
        log("forwarding OFF")


def main():
    def stop(*_a):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if not HDMI_STATUS or not REMOTE:
        log("HDMI_STATUS and REMOTE must be set (see config.env.example)")
        sys.exit(2)
    log("hdmi-switch-kvm started (HDMI=%s, remote=%s)" % (hdmi_status(), REMOTE))
    last = hdmi_status()
    while True:
        st = hdmi_status()
        if st != last:
            log("HDMI -> %s" % st)
            last = st
        if st == "disconnected":
            run_forward()
            time.sleep(0.5)
        else:
            time.sleep(0.25)


if __name__ == "__main__":
    main()
