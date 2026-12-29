# Operator guide: what you need to bring

SCCP does nothing city-specific on its own. Everything that makes it
*your* city lives in one folder, a **city pack**: `cities/<id>/`.
This guide lists what goes in it, in the order that is easiest to get.

You can start with only the first two items. The app will run, and
`/setup` will tell you, item by item, what is still a placeholder.

> **Read `SAFETY.md` first.** This software computes plans and checks them
> against limits you supply. It is not certified, and it must not drive
> real signals until your authority has signed off.

## The inputs

| # | Input | Who has it | Needed to |
|---|-------|-----------|-----------|
| 1 | City basics | you | open the map in the right place |
| 2 | Road map | OpenStreetMap | draw and route corridors |
| 3 | Signal list | OpenStreetMap first, authority later | know which junctions a corridor crosses |
| 4 | Safety limits | traffic authority | bound every plan and every hold |
| 5 | Traffic counts | authority or a survey | estimate who gains and who loses |
| 6 | People | you | record who drafts and who approves |
| 7 | Controller connection | controller vendor | reach real signals |
| 8 | Starting routes | optional | have something to open on day one |

### 1. City basics
Name, country, the authority that runs the signals, time zone, which side
traffic drives on, and a bounding box (south, north, west, east in decimal
degrees). Drive side matters: the comparison replay draws vehicles on the
correct side of the road.

### 2. Road map
A road network as GraphML, with `highway`, `name`, `length` and `geometry`
on edges. With [OSMnx](https://osmnx.readthedocs.io/):

```python
import osmnx as ox
G = ox.graph_from_place("Pune, India", network_type="drive")
ox.save_graphml(G, "pune.graphml")
```

(Downloading is not done by SCCP. The OSMnx snippet is the usual route; it
needs network access and is not part of this project's tests.)
Only trunk, primary, secondary and tertiary roads are kept.

### 3. Signal list
A GeoJSON file of Points, one per signalised junction.

* **First pass, from OpenStreetMap:** every `highway=traffic_signals`
  node (Overpass Turbo export works). OSM is incomplete. Some real
  signals are missing and some listed ones have been removed.
* **Proper version:** the authority's inventory, exported as the same
  GeoJSON. Then set `signals_source` to `authority` in `city.json`.

Build the pack data from items 2 and 3:

```bash
python tools/new_city.py --id pune --name Pune \
  --graphml pune.graphml --signals pune_signals.geojson \
  --drive-side left --timezone Asia/Kolkata \
  --authority "Pune Municipal Corporation"
python run_app.py --city pune
```

### 4. Safety limits
Eight numbers, each with a source and a *confirmed* flag:

| Limit | Meaning |
|---|---|
| `min_green_s` | shortest green any stage may have |
| `min_amber_s` | shortest amber |
| `min_all_red_s` | shortest all-red between stages |
| `max_green_s` | longest green any stage may have |
| `max_cycle_s` | longest signal cycle |
| `pedestrian_min_green_s` | green a pedestrian stage must cover |
| `max_hold_s` | longest a corridor may be held green |
| `recovery_s` | gap between two held windows so side streets can clear |

These are policy. They come from your authority's rules, not from this
repository. The shipped values are placeholders so the app can run. To
confirm one, open `/setup`, press *Confirm*, enter your name and where the
value comes from. Confirmation is recorded in the audit log.

### 5. Traffic counts
Vehicles per hour on a typical main road and side street, a morning and
evening peak, a saturation flow per lane, and a default lane count.
Without counts the preview still runs, labelled as placeholders. With
counts from a survey, confirm them in `/setup` and name the source.

### 6. People
Names of people who may draft and who may approve. An approver must differ
from the author. **The console does not check sign-in.** The name box is
the identity. Put the app behind your organisation's sign-in (reverse
proxy, VPN) before anyone relies on this.

### 7. Controller connection
`controllers.adapter` is `mock` (reaches nothing) or `sumo` (a simulator).
For real controllers write one adapter, a subclass of
`sccp.hal.SignalController` with `push_plan`, `get_status`,
`command_degrade` and `request_restore`. The adapter must refuse hardware
that has no safety kernel of its own. The hold command (`schedule_hold`)
exists in the SUMO adapter only.

### 8. Starting routes
Optional. A start and end point for each, inside the bounds. They are
built into draft corridors when the app starts.

## Configuring with Claude

`/setup` has a panel for describing your city in plain words. Two ways to
use it:

* **Your own API key.** Paste it into the page. It goes to the Anthropic
  API with that one request and is not stored or logged.
* **Copy and paste.** The page builds a prompt. Paste it into any Claude
  chat, then paste the answer back.

Either way Claude only *proposes* a change. You see a table of exactly what
would change and press *Apply*, with your name. Three things are enforced
by code and cannot be done through Claude:

1. The list of people is typed by you.
2. A safety limit Claude suggests is saved as **unconfirmed**. Confirming
   is a separate step by a named person who cites a source.
3. Traffic counts stay marked as placeholders until a person confirms them.

After applying, restart the app so every part picks up the change.

## `city.json` reference

See `sccp/city.py` for the full schema. Unknown safety keys, bounds that
are not ordered, demo routes outside the bounds, and limits that break the
safety envelope are all refused when the pack loads.
