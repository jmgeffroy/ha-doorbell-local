# Doorbell Local — RFID card & PIN management for Home Assistant

[![hacs][hacs-badge]][hacs-url]

Local, cloud-free management of the **RFID cards and PIN codes** of a Tuya/sun8i RFID
door controller (sold as **X5_83225** and similar white-label doorbell/access units).

The integration talks directly to the device's on-board **MSG server over TCP**, on your LAN.
No cloud, no account, **no root**, no firmware modification — the server is running from
the factory, so this works on an unmodified device.

> **Scope:** this integration manages *cards and PINs*. Opening the door is handled by
> whatever relay your unit drives — commonly a Tuya relay via
> [LocalTuya](https://github.com/xZetsubou/hass-localtuya). See [Opening the door](#opening-the-door).

---

## Features

**Network (MSG server, instant, no reboot):**
- **Sensor** `enrolled cards` — count + full list (UID + manager/user) as attributes.
- **Service `revoke_card`** — remove a card by its UID. Immediate.
- **Service `refresh`** — re-read the card database on demand.

**PIN management (v2 — via the ICCardDB file + a UART bridge):**
- **Sensor** `staged PIN codes` — the HA-held roster.
- **Service `set_pin`** — set a 4-digit PIN on a badge.
- **Service `add_code`** — create a **standalone PIN** (a "virtual card": opens with no
  physical badge), with an optional label, owner **email and phone** (both optional).
- **Service `update_contact`** — change an entry's label / email / phone (leaves the PIN).
- **Services `remove_entry` / `import_cards` / `stage`** — manage the roster / regenerate the file.

**Per-code entities (v2.1):** every code exposes editable `text` entities (PIN, phone,
email) and a `button` to delete it. They appear/disappear as codes are created/removed, so
you can manage everything inline from a dashboard (see [`dashboard/`](dashboard/)) or from
the device page. A phone number lets the dashboard build a one-tap **WhatsApp** link
(`wa.me`) to send the owner their code.

> ⚠️ Since v2.1 the roster sensor and the PIN text entity expose the **PIN value** (needed
> to edit/send it from the table). Home Assistant is local and admin-only — an accepted
> trade-off; the component still never writes PINs to the log.

HA is the source of truth for PINs (the device does not expose them). These services
(re)generate `/config/www/ICCardDB0.ext`, served at `/local/ICCardDB0.ext`. A small
**UART bridge** at the device (an ESP32, or any always-on machine wired to the doorbell's
serial console — which is an unauthenticated root shell) then applies it with one line:
`wget -O /data/ICCardDB0.ext http://<ha>:8123/local/ICCardDB0.ext ; rm -f /data/ICCardDB1.ext ; sync ; reboot`.
Applying a PIN change requires that bridge + a reboot (~1 min); listing/revoking do not.

A ready-made dashboard + scripts (create a code, email it to its owner) is in
[`dashboard/`](dashboard/).

### On adding cards

There is **no network "add card" command** — over the network you can only list and revoke.
But with the UART bridge above you *can* add cards (and set PINs) by regenerating the ICCardDB
file. Without the bridge, enrol via the physical master-card procedure, then manage from HA.

---

## Installation

### HACS (recommended)

1. HACS → **Integrations** → ⋮ → **Custom repositories**
2. Add `https://github.com/jmgeffroy/ha-doorbell-local`, category **Integration**
3. Install **Doorbell Local**, then **restart Home Assistant**

### Manual

Copy `custom_components/doorbell_local/` into your Home Assistant `/config/custom_components/`
directory and restart.

### Configuration

**Settings → Devices & Services → Add Integration → “Doorbell Local”**, then enter the
device's **IP address** (default port `34952`). The config flow verifies the connection
before creating the entry.

> 💡 **Reserve the device's IP in your router's DHCP settings.** These units use DHCP and
> the integration is addressed by IP.
>
> 💡 **Finding the IP:** the device does not always announce itself. If you cannot find it in
> your router's client list, a serial (UART) console gives it up with `ifconfig eth0`.
> Note that port scanners often report the port as *filtered* — the server only answers
> properly framed connections, so trust the integration, not `nmap`.

### Several doorbells (v2.2)

Add one config entry per device. Each entry keeps its **own roster**, and each publishes
its **own ICCardDB file** — that is what the **ICCardDB file name** field is for.

| Doorbell | File name | Served at |
|---|---|---|
| first (default) | `ICCardDB0.ext` | `/local/ICCardDB0.ext` |
| second | e.g. `ICCardDB0_gate.ext` | `/local/ICCardDB0_gate.ext` |

Leaving the default on an existing entry changes nothing: **upgrading to v2.2 requires no
migration.** Give every additional doorbell a distinct name — the config flow refuses a
name already taken, because two entries sharing one file would overwrite each other and
“Apply” on one would push the *other* one's codes.

Each doorbell then needs its own entry in the UART agent, pointing at its own URL:

```python
DOORBELLS = {
    "front":  {"port": "/dev/ttyUSB0", "file_url": "http://ha.local:8123/local/ICCardDB0.ext"},
    "gate":   {"port": "/dev/ttyUSB1", "file_url": "http://ha.local:8123/local/ICCardDB0_gate.ext"},
}
```

#### Enrolling a badge, and one badge for several doors

The console announces the UID of **any** card presented to the reader, enrolled
or not:

```
15:32:33 idcard num 0 b4329fdd
15:32:33 NO card,ICCard type:0 userid:65535      <- userid 65535 = unknown card
```

The agent keeps the last one and publishes it in `GET /health` as `last_card`
(uid, age, known). Present the card, give it a label, press **Inscrire le badge
présenté** — no need for the doorbell's own admin menu.

This UID deliberately travels through the health endpoint and **not** through
the unlock webhook. Unlock automations only check which doorbell sent the event,
so a "card seen" message on that channel would open the door for any unknown
card.

**The holder.** The learn button also carries the *Email* and *Téléphone*
fields of the form into the roster, and every entry exposes them as editable
rows afterwards — so a badge is tied to a person, not just to a label.

**One badge, several doors.** The ICCardDB file is the authority: a doorbell
accepts the card the file describes, whether or not it ever enrolled it. Writing
the same UID into each roster is therefore enough — tick *Inscrire sur toutes
les portes*, or call `doorbell_local.add_card` once per `entry_id`. Then Apply on
each door.

For a badge registered on one door only, each entry carries **one switch per
other door** — *« ouvre Doorbell RDC »*. On adds the UID to that door's roster,
off removes it. A switch, not a button: it answers *does this badge open that
door?* in the same place it changes the answer, and it can be turned back.
No switches appear while a single doorbell is configured.

**Identity follows the badge.** Editing a label, email, phone or PIN writes it
to every door that holds the same UID. Only *membership* is per door — that is
what the switches are for. Without this, correcting an email meant retyping it
door by door, and the first one forgotten made the record diverge in silence.

#### Saying *which* doorbell

Every service takes an optional **`entry_id`**. With a single doorbell you may omit it.
With two, the integration **refuses to guess** — it raises `Plusieurs doorbells :
préciser 'entry_id'` rather than risk writing a code to the wrong door. The field is a
drop-down in *Developer tools → Actions*; switch that call to YAML to read the id.

The dashboard package resolves it for you: an `input_select.doorbell_target` names the
door, and a single table maps that name to the integration entry **and** to the agent key.
Fill it once, at the top of `doorbell_create_code`:

```yaml
targets: &doorbell_targets
  Sous-sol: { entry: "01J...", agent: "sous-sol" }
  RDC:      { entry: "01K...", agent: "rdc" }
```

The “Apply” script reuses the same table through the YAML anchor, so the mapping exists
in exactly one place. The select's options must match the table's keys word for word.

and one `rest_command` per doorbell, addressing it with `?id=`:

```yaml
rest_command:
  doorbell_apply_front:
    url: "http://AGENT_HOST:8765/apply?id=front"
    method: POST
    headers:
      X-Token: "your-token"
```

The `staged_file` attribute of the *staged PIN codes* sensor always tells you which URL a
given entry publishes — copy it into `file_url`.

> ⚠️ Each USB-UART adapter must expose a **unique serial number**, otherwise the port names
> are not stable (many CH340 clones share one, which makes them impossible to tell apart).

---

## Entities

| Entity | Description |
|---|---|
| `sensor.doorbell_<host>_enrolled_cards` | State = card count. Attributes: `cards` (list of `{uid, type}`), `managers`, `users`. |
| `sensor.doorbell_<host>_staged_pin_codes` | State = number of staged PINs. Attribute `entries` (list of `{uid, label, type, email, phone, pin, virtual}`). |
| `text.doorbell_<host>_<label>_pin` / `_phone` / `_email` | One per code — editable inline (v2.1). Setting the PIN regenerates the file. |
| `button.doorbell_<host>_supprimer_<label>` | One per code — deletes it from the roster (v2.1). |

## Services

### `doorbell_local.revoke_card`
| Field | Required | Description |
|---|---|---|
| `uid` | yes | Card UID in hex, e.g. `940cbbe1` — exactly as shown in the sensor attributes. |
| `entry_id` | no | Only needed if you have several doorbells configured. |

### `doorbell_local.revoke_room`
| Field | Required | Description |
|---|---|---|
| `room` | yes | Room id. Cards enrolled by the default procedure use room `0`. |
| `entry_id` | no | |

### `doorbell_local.set_pin`
| Field | Required | Description |
|---|---|---|
| `room` | yes | Room / user id whose code is being changed. |
| `pin` | yes | Digits only (4 for a user code, 6 for admin/public). |
| `entry_id` | no | |

PINs are **never written to the log**. The code `914900` is reserved and rejected by the firmware.

### `doorbell_local.refresh`
Forces an immediate re-read of the card database.

---

## Opening the door

### Entering a PIN at the keypad

Type the PIN, then `#`. **Do not press `*` first.**

```
1234 #       opens the door
* 1234 #     silently ignored
```

The leading `*` starts a *public password* entry — a separate mechanism, stored
elsewhere in the firmware — so the keypad never compares your digits against the card
PINs this integration writes. The failure is completely silent: no beep, and not a
single line in the UART console. It cost us an evening of wrong conclusions, so it is
worth stating plainly.

> ⚠️ **Change the factory codes before you mount the unit.** `AdminPwd` (999999),
> `UnlockPwd` (654321) and `HostagePwd` (123456) ship enabled. And beware a second
> firmware quirk: public passwords are compared **in reverse** — the factory
> `654321` is opened by typing `123456`, the most guessed code there is.

### Reacting to a valid code (access events)

**The firmware does not expose keypad unlocks to Tuya.** Its DP set is camera-only —
there is no lock, PIN, card or user data point. An automation that waits for the
doorbell to *report* an unlock will therefore never fire when someone types a code.

The UART console is the only place where it is visible:

```
========pwd = 1234=======
Public pwd is error!
User  2 pwd is ok!          <- the PIN matched, and whose it is
=======Dev Lock on!======   <- the doorbell energises its lock output
=======Dev Lock off!======  <- released 2 s later
```

Give a doorbell an `event_url` in the agent and it will POST to that Home Assistant
webhook on every unlock:

```json
{"doorbell": "front", "event": "unlock", "user": 2, "source": "keypad", "ts": 1760000000}
```

`source` is `keypad`, `card` or `remote`. `user` is the firmware's own index, so you
also get an **access log**: who opened, and when — information no other channel
exposes. Two unlocks within 3 seconds count as one, and the identity is only attached
when it was announced in the preceding 5 seconds.

Use `local_only: true` on the webhook. It opens a door: it has no business being
reachable from outside your network.

### Driving the strike

This integration deliberately does **not** drive the lock — on these units the strike is wired
to a relay that is usually exposed as its own Tuya device. With
[LocalTuya](https://github.com/xZetsubou/hass-localtuya) providing a switch entity, a template
lock gives you a proper `lock.*` entity (the relay is momentary / "inching", so it releases itself):

```yaml
lock:
  - platform: template
    name: Front door
    unique_id: front_door_strike
    value_template: "{{ is_state('switch.YOUR_RELAY', 'off') }}"
    lock:
      - service: switch.turn_off
        target: { entity_id: switch.YOUR_RELAY }
    unlock:
      - service: switch.turn_on
        target: { entity_id: switch.YOUR_RELAY }
```

---

## Examples

Revoke a lost badge from a dashboard input:

```yaml
alias: Revoke badge
trigger:
  - platform: state
    entity_id: input_button.revoke_badge
action:
  - service: doorbell_local.revoke_card
    data:
      uid: "{{ states('input_text.badge_uid') }}"
```

Rotate a tenant's PIN monthly:

```yaml
alias: Monthly PIN rotation
trigger:
  - platform: time
    at: "04:00:00"
condition:
  - condition: template
    value_template: "{{ now().day == 1 }}"
action:
  - service: doorbell_local.set_pin
    data:
      room: 3
      pin: "{{ range(1000, 9999) | random }}"
```

---

## Protocol notes

The device exposes a message server on **TCP 34952**. Requests use a 20-byte little-endian
header — a `0x6666AAAA` marker, a 32-bit command id, a 64-bit room/user id — optionally followed
by a payload; one TCP connection per command. The card list comes back as 5-byte records
(`type` byte + `uid` u32 LE).

**There is no authentication.** Anyone able to reach TCP 34952 can list and revoke cards.
Keep these devices on a trusted or isolated VLAN, and do not expose that port to the internet.

## Compatibility

Developed against an **X5_83225** (Allwinner sun8i, Tuya firmware). Other white-label units
built on the same firmware are likely to work. Reports welcome via
[issues](https://github.com/jmgeffroy/ha-doorbell-local/issues).

## Disclaimer

Not affiliated with Tuya or any device manufacturer. This integration was developed by
analysing a device the author owns, for interoperability with Home Assistant. It manages a
**physical access control system** — test changes carefully, and keep a physical master card
and a way back in.

## License

MIT — see [LICENSE](LICENSE).

[hacs-badge]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs-url]: https://github.com/hacs/integration

## Driving the strikes from a wired relay

A Waveshare *Modbus POE ETH Relay* replaces a Wi-Fi relay on the opening path:
PoE for power, Ethernet for control, dry contacts for the strikes.

What makes it the right part is not the wiring but **the timed pulse**: Modbus
function `0x05` on register `0x0200 + channel`, the value carrying the duration
in units of 100 ms (max `0x7FFF`). The module holds the count itself, so the
strike releases even if Home Assistant, the network or the agent vanish
mid-opening. Measured: channel 1 closed at 2 s, open again at 7 s for a 5 s
request.

Never replace that with a plain coil write followed by a `delay` in an
automation — an outage at the wrong moment would leave the door open.

The agent exposes `POST /relay?id=<door>`; the door-to-channel map lives in
`doorbells.json` and nowhere else:

```json
"relays": {
  "host": "192.168.68.70", "port": 502, "unit": 1,
  "doors": { "sous-sol": {"channel": 0, "seconds": 5},
             "rdc":      {"channel": 1, "seconds": 5} }
}
```

`GET /health` then also reports `relay_ok`, so the watchdog sees the box die.

Out of the box the module speaks neither Modbus TCP nor your subnet: it sits on
a factory address with the protocol off, which is why nothing answers on port
502. Configure it with Waveshare's **VirCom** (Windows), which finds it by
broadcast across subnets: set a static address, *Transfer Protocol* →
*Modbus TCP*, gateway type *non-storage*. Then reserve that address on the
router — static or not, nothing stops the DHCP server handing it to someone
else.

## When the console goes mute

A doorbell console talks continuously (~65 KB / 100 s), so **silence is never a
normal state** — it is a fault. `GET /health` has always reported it as
`silence_s`, and the HA watchdog alerts on it after 10 minutes.

That was a detector with no actuator. The adapter froze four times in 2026, and
each time the fix was a human walking to the device to unplug it: the doorbell
announced *"The door is open"*, nobody heard it, no webhook fired, no relay
pulsed. Worse, the freeze is not the failure `_reader` already caught — `read()`
raises nothing, it returns empty forever, so the reopen-on-exception path never
ran.

The agent now climbs a ladder, driven only by how long the console has been
silent:

| Silence | Action |
|---|---|
A **supervisor thread** runs this ladder — one that opens no port and reads
nothing. That is the whole point. On 2026-12-10 a doorbell stayed mute for
**nine hours**: `open: true`, `silence_s: 32008`, `usb_resets: 0`, and not one
line in the log. The ladder had not failed — it had never run. It lived inside
the read loop, that loop blocked in a `read()` the Windows driver never
returned, and recovery went down with it. **A recovery mechanism that lives in
the thread that can hang cannot repair a hang.** The supervisor also notices a
reader thread that has *died* and restarts it; health reports `reader_alive`
so the case is visible rather than silent.

| 120 s | close and reopen the port |
| 180 s, 240 s | cut and restore power to the device (`Disable-PnpDevice` / `Enable-PnpDevice`) — the replug itself |
| 300 s | reset the **hub** the port hangs off, and with it every other port on it |
| after that | give up, and let the 10-minute HA alert be the answer |

**`pnputil /restart-device` is not a replug.** It was the first rung's tool, and
on 2026-12-09 it returned success three times running — *"peripherique USB
reinitialise"* in the log, port reopened — on an adapter that stayed stone dead;
unplugging it by hand revived it in five seconds. Its restart is too light, and
because it *succeeds*, the `Disable`/`Enable` fallback behind it never ran. The
order is now reversed, and `pnputil` is only the fallback.

**The last rung goes for the hub**, because a hub port whose data lines fail is
not repaired by resetting what is plugged into it — power kept arriving while
the descriptors stayed unreadable (2026-12-08). It refuses any parent that is
not an external hub: a device plugged straight into the machine has a root hub
for a parent, and cutting that would take the keyboard with it.

Four points decide whether this helps or hurts:

**The clock measures the console, not the port**, and it starts when the agent
begins listening — not at the first successful open. Neither reopening nor
failing to open resets it, which is what lets the ladder climb.

**Every open is bounded, the first one included.** An unbounded first open
retried forever *inside* `_open`, so the read loop was never reached and the
ladder only ever protected a port that had opened at least once. That is the
wrong way round: the adapter is most often wedged precisely when the agent
starts, the device still in Windows error 31 (`ERROR_GEN_FAILURE`, *a device
attached to the system is not functioning*) — which is a driver-level freeze,
not a port held by another process.

**A `reboot` buys three minutes of grace.** Applying a roster ends in `reboot`,
so the doorbell legitimately goes quiet for about a minute. Without the grace
the agent would fight its own maintenance — apply, reboot, silence, USB reset,
longer silence, USB reset — and every *Apply* would fill the log with
recoveries, destroying the one signal the ladder exists for. The grace is set
in `send_line` rather than in `/apply`, so a hand-sent `reboot` is covered too.

**The USB reset needs administrator rights**, so the scheduled task must run
with highest privileges. Denied, it says so rather than pretending to heal.

**It works — and error 31 is recoverable after all.** On 10/12/2026 the sous-sol
adapter went into error 31 (`ERROR_GEN_FAILURE`, *a device attached to the system
is not functioning*); `/read` returned nothing, every reopen was refused. After
201 s of silence the ladder disabled and re-enabled the device, COM4 came back,
and the console resumed — with nobody touching the hardware. Two earlier failures
had each needed a physical replug, so this is the rung that justifies the whole
mechanism.

Note what that corrects: error 31 is a *driver-level* freeze, and `Disable-PnpDevice`
clears it. Do not confuse it with the adapter that has **left the bus**, which
enumerates as `USB\VID_0000&PID_0002` with *device descriptor request failed* and
reports no identity at all. That one cannot be restarted by anything, because there
is nothing to restart: it was a dying hub port, and only different hardware or a
different port fixes it.

**One rung still has no proof.** When `Disable-PnpDevice` itself fails with
*Échec générique* — seen on 10/12/2026 at 05:00, on both the device and its parent
hub — no Windows command can cut power to the port. `uhubctl` cannot work here at
all (libusb binds `winusb.sys`, which forbids opening a hub as a device), leaving
only VirtualHere's `vhfilter`, a filter driver that needs a reboot. Whether
releasing the handle before the dismount removes that failure is not yet known:
the fix for it landed after the last occurrence.

The ladder's timing logic is covered by
[`agent/test_recovery_ladder.py`](agent/test_recovery_ladder.py), which drives a
fake clock — no serial port, no hardware.
