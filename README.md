# hdmi-switch-kvm

Automatic software KVM that **follows a plain HDMI switch**: press the button to
give the monitor/TV to the other computer and your keyboard and mouse go with it;
press it again and they come back. No USB switch, no hardware KVM, no dummy plug.

It works even when the source machine is left with **no display at all** (the
HDMI switch disconnected its only monitor) — input is captured straight from
`/dev/input` and injected on the receiver through `/dev/uinput`, so no X11,
Wayland, portals or screen edges are involved.

```
            ┌──────────────────────────┐
            │  monitor / TV            │
            └────▲──────────────▲──────┘
                 │              │
          HDMI switch (button)  │
           ┌─────┴────┐   ┌─────┴─────────────┐
           │ desktop  │   │ laptop / receiver │
           │ (sender) │   │                   │
           └────┬─────┘   └────────▲──────────┘
    physical    │ evdev grab       │ uinput (virtual kbd + mouse)
    keyboard ───┘      SSH ────────┘
    + mouse          (only while HDMI is "disconnected")
```

## How it works

**Sender** (`hdmi-switch-kvm.py`, machine with the physical keyboard/mouse):

1. Polls a DRM connector status file, e.g.
   `/sys/class/drm/card2-HDMI-A-3/status`.
2. When it reads `disconnected` (the switch sent the monitor to the other
   machine): opens every keyboard/mouse evdev device, `EVIOCGRAB`s them and
   streams key / pointer / sync events over SSH to the receiver.
3. When it reads `connected` again: releases the grabs, closes the SSH
   session, and the devices belong to this machine again.

**Receiver** (`hdmi-switch-kvm-recv.py`, run on demand via SSH): creates two
virtual devices with `/dev/uinput` (`hdmi-switch-kvm-keyboard`,
`hdmi-switch-kvm-mouse`) and writes the received events into them. On EOF it
releases every key/button still held and removes the virtual devices.

If the receiver runs an edge-capturing KVM such as `lan-mouse`, set
`REMOTE_PAUSE_UNIT=lan-mouse.service`: the sender stops that user unit over SSH
before forwarding and starts it again afterwards. Without this, the injected
pointer reaching a screen edge on the receiver gets grabbed by that other KVM
(which is waiting for a peer that is not sending anything) and mouse/keyboard
appear to die there.

Because the sender grabs the devices at kernel level, its own desktop can be
completely headless (or locked, or have no monitor) while forwarding.

## Requirements

- Both machines: Linux, Python 3, [`python-evdev`](https://python-evdev.readthedocs.io/)
  (`python-evdev` on Arch, `python3-evdev` on Debian/Ubuntu/Pop!_OS).
- Sender: passwordless SSH access to the receiver; read access to
  `/dev/input/event*` (the included udev rule grants it to the active local
  user via `uaccess`); `systemd` user service optional.
- Receiver: write access to `/dev/uinput` (on most desktops logind's `uaccess`
  already grants it to the active local user; otherwise add a udev rule or put
  the user in the `input` group). SSH key of the sender in
  `~/.ssh/authorized_keys`.

Tested on: Arch Linux (sender, GNOME/Wayland, left headless while forwarding)
and Pop!_OS 24.04 / COSMIC (receiver). Both ends are plain Linux; any distro
with evdev/uinput should work.

## Install

### 1. Receiver

```sh
install -Dm755 hdmi-switch-kvm-recv.py ~/.local/bin/hdmi-switch-kvm-recv.py
```

Make sure the sender can reach it non-interactively:

```sh
ssh user@receiver 'python3 "$HOME/.local/bin/hdmi-switch-kvm-recv.py" < /dev/null' ; echo $?   # 0
```

### 2. Sender

```sh
install -Dm755 hdmi-switch-kvm.py ~/.local/bin/hdmi-switch-kvm.py

# let the active local user read /dev/input/event*
sudo install -Dm644 72-hdmi-switch-kvm-input.rules /etc/udev/rules.d/72-hdmi-switch-kvm-input.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=input --action=change

# configuration
install -Dm644 config.env.example ~/.config/hdmi-switch-kvm/config.env
$EDITOR ~/.config/hdmi-switch-kvm/config.env

# systemd user service
install -Dm644 hdmi-switch-kvm.service ~/.config/systemd/user/hdmi-switch-kvm.service
systemctl --user daemon-reload
systemctl --user enable --now hdmi-switch-kvm.service
journalctl --user -u hdmi-switch-kvm -f
```

Find your connector: with the switch on the **sender**, run

```sh
for f in /sys/class/drm/card*-*/status; do echo "$f: $(cat "$f")"; done
```

Pick the one that is `connected` and turns `disconnected` when you press the
switch (e.g. `card2-HDMI-A-3`). Set it as `HDMI_STATUS`, set `REMOTE` to the
SSH target of the receiver, and you are done.

## Configuration (`~/.config/hdmi-switch-kvm/config.env`)

| Variable | Meaning |
|---|---|
| `HDMI_STATUS` | **required** — path of the DRM connector status file |
| `REMOTE` | **required** — SSH destination, e.g. `user@receiver-host` |
| `SSH_BIN` | ssh binary (default `/usr/bin/ssh`) |
| `SSH_OPTS` | extra ssh options (default `BatchMode=yes`, `ConnectTimeout=5`, keepalives) |
| `REMOTE_CMD` | command run on the receiver (default `python3 "$HOME/.local/bin/hdmi-switch-kvm-recv.py"`) |
| `REMOTE_PAUSE_UNIT` | optional `systemd --user` unit on the receiver to stop while forwarding and start again afterwards (e.g. `lan-mouse.service`) |

Manual test without systemd (logs on stderr):

```sh
HDMI_STATUS=/sys/class/drm/card2-HDMI-A-3/status REMOTE=user@receiver \
  python3 hdmi-switch-kvm.py
```

Tip: to switch manually, point `HDMI_STATUS` at any file you control that
contains `connected` or `disconnected`.

## Notes and limitations

- One trigger connector, one receiver.
- Only input is forwarded: no clipboard, audio or files (use SSH/other tools for
  those). The stream itself is carried inside the SSH connection.
- Device auto-detection: pointers are devices exposing `BTN_LEFT`; keyboards are
  devices exposing the letter keys `KEY_A`..`KEY_Z`. Anything else (power
  buttons, audio jacks, media-only interfaces with no letters) is left alone.
  Composite devices exposing both a mouse and a keyboard interface are handled
  as their separate evdev nodes.
- The receiver's libinput applies its own pointer acceleration; key LED state
  (Caps Lock, etc.) is not synced back.
- While forwarding, the sender gets no input (its keyboard/mouse are grabbed) —
  that is the point: they now belong to the receiver.
- Keys/buttons held when the switch is pressed back are released automatically
  when the SSH stream closes.
- If the sender runs `lan-mouse`/similar for edge-crossing, it can coexist: this
  tool grabs the evdev devices so no pointer events reach the compositor while
  forwarding. On the **receiver** side, pause such tools while forwarding with
  `REMOTE_PAUSE_UNIT` (see above): the receiver's edge capture would otherwise
  swallow the injected pointer when it touches a screen edge (for example the
  edge facing the sender's desktop).
- `python-evdev` is imported as `evdev`; on Debian/Ubuntu install
  `python3-evdev`.

## Prior art

There are several great tools in this space; this one fills a small niche:

- [rkvm](https://github.com/htrefil/rkvm) / [evkvm](https://github.com/evan-goode/evkvm) —
  evdev → network → uinput KVM; switching is done with a keyboard shortcut.
- [lan-mouse](https://github.com/feschber/lan-mouse), [Deskflow](https://github.com/deskflow/deskflow),
  [Input Leap](https://github.com/input-leap/input-leap), [Hydra](https://github.com/PacAnimal/hydra) —
  software KVMs driven by pointer movement across a screen edge (and/or hotkeys);
  they need a display server and a real screen edge on the sending side.
- [pablo-collantes/hdmi-kvm](https://github.com/pablo-collantes/hdmi-kvm) — uses
  DDC/CI to *switch the monitor* from a hotkey, with a patched lan-mouse for input.
- [mevdschee/usb-soft-kvm](https://github.com/mevdschee/usb-soft-kvm) — the opposite
  direction: a USB switch moves the keyboard and the monitor follows via DDC/CI.
- [CappyT/VFIO-Switcher](https://github.com/CappyT/VFIO-Switcher) — hotkey-grabs
  evdev input and runs scripts to switch monitor inputs.
- [AeyeOps/aeo-kvm](https://github.com/AeyeOps/aeo-kvm) — Logitech HID++ multi-host
  + LG TV WebSocket input switching.

`hdmi-switch-kvm` is for the case where the **video switch is the source of
truth** (a cheap push-button HDMI switch), the sender may end up headless, and
you want the keyboard/mouse to follow without any hotkey, display server, or
screen edge.

## License

MIT — see [LICENSE](LICENSE).
