# Knulli2Switch

Use an Anbernic handheld running KNULLI as a wireless controller for Nintendo
Switch 2. Knulli2Switch emulates an original Switch Pro Controller over
Bluetooth Classic HID.

## Compatibility

Tested on the **Anbernic RG40XX H** running **KNULLI 2026.05 Scarab**.
It should also work on other H700-based handhelds running KNULLI, provided
they have compatible Bluetooth hardware, input devices and display drivers.
Other models have not been tested; button mappings, exit shortcuts and
screen blanking may differ. Test the exit shortcut with `--keep-screen-on`
before using automatic screen blanking on a different model.

Gameplay, connection/reconnection, screen blanking and exit to EmulationStation
have been tested on the RG40XX H.

## Installation / upgrade

1. Stop Knulli2Switch if it is running.
2. Extract the ZIP to the handheld.
3. In the extracted directory, run as root over SSH:

   ```sh
   sh install.sh
   ```

4. Refresh the Ports list (or restart EmulationStation if necessary).
   Launch **Knulli2Switch** from **Ports**.

Existing custom input mappings, pairing information and logs are preserved.
No external packages need to be installed on the tested KNULLI firmware.

## Usage

1. Enable Bluetooth in KNULLI and disconnect other Bluetooth peripherals.
2. Launch Knulli2Switch from Ports. The handheld display automatically darkens.
3. On Switch 2, open **Controllers > Change Grip/Order** and connect the
   **Pro Controller**. The app supplies an initial L+R pulse during setup.
4. Play normally. The session has no time limit and remains available
   for reconnection if the console disconnects.
5. Hold **Fn + Start** for at least 1.5 seconds (two seconds recommended)
   to exit. Allow several seconds for Bluetooth cleanup and restoration
   of the display before returning to EmulationStation.

## Controls

| RG40XX H | Switch |
|---|---|
| A / B / X / Y | A / B / X / Y |
| D-pad | D-pad |
| Left / right sticks | Left / right sticks |
| L1 / R1 | L / R |
| L2 / R2 | ZL / ZR |
| L3 / R3 | Left / right stick click |
| Select | Minus |
| Start | Plus |
| Select + Start | HOME |
| Fn + Start (hold 1.5 s) | Exit controller mode |

Press Select and Start together for HOME. During the chord, Plus and Minus
are suppressed, including on staggered release. If one is pressed noticeably
before the other, that individual button may register first. Fn + Start
takes precedence over HOME if all three buttons are pressed.

## Logging and SSH options

Normal use records **errors only**, including startup failures, unexpected
worker termination and restoration failures. Successful launches, routine
input, pairing, normal disconnects and reconnects do not add log entries.
Existing logs are retained; they are not erased on launch.

For troubleshooting, exit the running instance first, then launch via SSH:

```sh
/userdata/roms/ports/Knulli2Switch.sh --verbose
/userdata/roms/ports/Knulli2Switch.sh --debug
/userdata/roms/ports/Knulli2Switch.sh --debug --hci
```

Run only one of these commands at a time.

| Option | Effect |
|---|---|
| `--verbose` | Lifecycle, pairing, reconnect and diagnostic summary; daemon output |
| `--debug` | Verbose logging plus button events and HID packet details |
| `--hci` | Opt-in Bluetooth HCI capture plus verbose session diagnostics |
| `--keep-screen-on` | Leave the handheld display active |
| `--timeout SECONDS` | Optional session limit (0 = unlimited) |
| `--help` | List command-line options |

HCI capture is disabled by default, uses btmon or a passive native HCI monitor
when available, and has a 16 MiB per-run limit. Captures may contain sensitive
Bluetooth traffic; share them only when necessary.

Logs are located in `/userdata/system/logs/`:

- `knulli2switch.log` — application errors, or detailed logs when opted in.
- `knulli2switch-launcher.log` — launcher/Python stderr (including errors
  before application logging is initialized).
- `knulli2switch-diagnostics.txt` — current diagnostic summary, opt-in only.
- `knulli2switch-daemon.log` — raw Bluetooth daemon output, opt-in only.
- `knulli2switch-hci-*.btsnoop` and `knulli2switch-hci-status-*.txt` — optional HCI captures.

A normal successful run may produce no new application log. Previously saved
diagnostics may remain from an earlier verbose run. Raw daemon output is
not captured by the app in normal mode; detected daemon/worker failures are
recorded in the application log.

## Recovery

If you cannot exit with the physical shortcut, connect over SSH and run:

```sh
/userdata/roms/ports/Knulli2Switch.sh --stop
```

To restore the saved brightness without stopping controller mode:

```sh
/userdata/roms/ports/Knulli2Switch.sh --screen-on
```

The `--screen-probe` option inspects the display interfaces without changing
them. A controller launched over SSH can also be stopped with Ctrl+C.
If the OS or hardware freezes, reboot the handheld. If required, use
`--screen-on` after reboot to recover the saved brightness.

## Technical notes and limitations

- The application temporarily uses a compatible Bluetooth daemon configuration
  when needed and restores the original daemon and adapter settings on exit.
  Other Bluetooth peripherals and audio services should not be used concurrently.
- Screen blanking uses a compatible backlight interface or the verified H700
  Allwinner display brightness interface. It does not suspend the handheld.
- The tested input device is `/dev/input/event1` on RG40XX H. Optional
  individual button and stick mapping overrides can be placed in
  `/userdata/system/knulli2switch/input-map.json`. The physical HOME and exit
  chords are independent of these overrides.
- Rumble, motion controls, Capture and native Switch 2 controller-specific
  features are not implemented. This is an original Switch Pro Controller
  emulation, not an official Nintendo accessory.
- If pairing is rejected for a different console, the `--peer XX:XX:XX:XX:XX:XX`
  option allows specifying its Bluetooth address explicitly.

## Uninstall

Stop controller mode and run:

```sh
sh /userdata/system/knulli2switch/uninstall.sh
```

Logs are retained.

## Credits and license

Uses MIT-licensed NUXBT controller protocol implementation:
https://github.com/hannahbee91/nuxbt

The included NUXBT-LICENSE.txt contains the upstream license.

## Disclaimer

Knulli2Switch is an independent, unofficial interoperability project created entirely by AI. It is not affiliated with, endorsed by, sponsored by, or licensed by Nintendo, Anbernic or KNULLI. All third-party trademarks are the property of their respective owners and are used solely to identify compatible products.
