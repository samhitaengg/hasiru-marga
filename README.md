# SCCP — Signal Control Plane

Vendor-neutral, safety-gated traffic signal coordination, open source
(Apache-2.0). It is city-agnostic: everything about one city lives in a
**city pack** under `cities/<id>/`, and Bengaluru ships as the worked
example. Bring a road map, a signal list and your authority's limits, and
it gives operators a console for planning and approving "green corridors"
(a held green that moves down a road), a preview of who gains and loses,
and a simulator replay. It talks to field controllers through a hardware
abstraction layer.

> **Not for live signals.** Read [SAFETY.md](SAFETY.md). Start with the
> [operator guide](docs/OPERATOR_GUIDE.md) to see what inputs a city needs.

Try it: `pip install -e ".[dev]" && python run_app.py`, open
`http://localhost:8100/console`, then `/setup` to see what a city still
needs. Use `--city <id>` for another pack, and `tools/new_city.py` to
make one.

## Architecture rule (non-negotiable)

The control plane emits **validated timing plans** — never lamp states.
The field controller keeps its own safety kernel (conflict monitor,
min-green/amber/all-red enforcement, watchdog fallback). Adapters for
hardware without such a kernel are **refused at fleet registration**.
This is defence in depth: plans are validated here (pydantic gate in
`models/plan.py`), then re-validated by the field device, which may be
stricter.

```
 ┌────────────────────────────────────────────────────────┐
 │  engine/      Webster timing · green-wave offsets ·    │
 │               capacity-bounded published windows       │
 ├────────────────────────────────────────────────────────┤
 │  models/      TimingPlan (validated) · SafetyEnvelope  │
 │               ConflictMatrix · Corridor · GreenWindow  │
 ├────────────────────────────────────────────────────────┤
 │  hal/         Fleet (rollout, watchdog sweep, audit)   │
 │               ├─ MockController   (tests, dev)         │
 │               ├─ SumoController   (digital twin/TraCI) │
 │               └─ <YourVendorController>  ← add here    │
 ├────────────────────────────────────────────────────────┤
 │  audit/       hash-chained JSONL — tamper-evident      │
 │  api/         FastAPI + ops status board               │
 └────────────────────────────────────────────────────────┘
```

Plug-and-play, concretely: adding a vendor = one subclass of
`SignalController` (`push_plan`, `get_status`, `command_degrade`,
`request_restore`). Nothing above the HAL changes.

## Fail-degraded ladder

`CENTRAL_PLAN → LOCAL_ACTUATED → LOCAL_FIXED_TIME → FLASHING_AMBER → DARK`

Rungs descend automatically (field watchdog); climbing back up is an
explicit, audited `request_restore` that the field kernel may refuse.

## The demand-shaping loop

`GreenWindow` is the publishable artifact ("corridor coordinated at
40 km/h, 07:30–08:00"). `engine/capacity.py` sizes it against physical
capacity — saturation flow × lanes × g/C × duration — advertises only a
margin of it, and adapts day-over-day: saturated windows shrink, quiet
windows extend, with a 10-minute floor that flags "this corridor needs
capacity, not timing" for the infrastructure report.

## Quick start

```bash
pip install -e ".[dev]"
pytest                              # 74 tests: safety gate, wave math,
                                    # capacity loop, HAL rejection paths,
                                    # trip advisor and its safety rules
python run_app.py                   # traveler app + control room, port 8100
python examples/demo_corridor.py    # end-to-end on real Bengaluru signals
uvicorn sccp.api.app:app --reload   # ops board at http://localhost:8000
```

The demo builds a 4-junction, ~4.8 km corridor from the waypoints in
your original pygame sim, snapped to real OSM signals; runs Webster →
coordination → capacity sizing → fleet rollout (with one junction
deliberately rejecting the plan) → window adaptation → audit
verification.

## Honest placeholders (replace before any real claim)

- **Traffic counts** in the demo are invented. Feed real classified
  counts (camera/manual survey) into `StageDemand`.
- **Distances** use haversine × 1.25 detour factor. Run
  `network.loader.along_road_distances` on the machine holding
  `bengaluru_road_graph.graphml` for true along-road distances.
- **Saturation flow** defaults to 1650 PCU/hr/lane; calibrate for
  mixed traffic per corridor.
- **Two-way coordination**: v1 coordinates one direction (standard
  practice: inbound AM, outbound PM). Two-way bandwidth optimization
  (e.g. MAXBAND-style) is a v2 engine module.
- **SumoController** is now exercised end-to-end by `sim/run_experiment.py`
  against SUMO 1.27 (see below).

## Simulation layer (`sim/`)

The digital twin is driven through the SAME path real hardware will be:
engine → validated TimingPlan → `Fleet.rollout` → `SumoController` →
SUMO, with every push on the audit chain.

```bash
pip install eclipse-sumo traci sumolib   # SUMO binaries via pip
python sim/run_experiment.py
```

- `build_network.py` — corridor geometry at true signal spacing (a
  7-signal chain from the real OSM inventory, 294–568 m apart, running
  Murphy Road onto Swamy Vivekananda Road / Old Madras Road), 2 lanes/direction main @ 40 km/h + cross roads.
- `build_demand.py` — heterogeneous demand: 55% two-wheelers, 28% cars,
  12% autos, 5% buses, each with realistic speed-factor spread.
- `run_experiment.py` — identical demand and Webster plans, two
  scenarios: all-offsets-zero vs. engine green wave. Reports corridor,
  opposing, AND cross-street metrics (a wave that helps the main road
  by strangling side roads is not a win).

Reference result (seed 42, 75.9 s common cycle):

| metric (mean/veh)     | uncoordinated | green wave | delta |
|-----------------------|--------------:|-----------:|------:|
| corridor travel time  |       487.0 s |    419.0 s | −14 % |
| corridor waiting time |        74.2 s |     32.0 s | −57 % |
| opposing time loss    |       108.0 s |     95.6 s | −11 % |
| cross time loss       |        30.1 s |     30.3 s |  ~0 % |

≈ 13 corridor vehicle-hours of delay saved per demand hour, side
streets unharmed. A physics note that matters for corridor selection:
an earlier run on 2.8 km-spaced junctions showed **zero** benefit —
platoons disperse over long links, so green waves need ≲900 m spacing.
The twin caught that; a slide deck wouldn't have.

## Interactive simulation (`sim/run_interactive.py`)

Watch the network live in **sumo-gui** while controlling every signal
from a browser panel at `http://localhost:8100` — the BTP control room
in miniature:

```bash
python sim/run_interactive.py --gui --main-nb 900 --cross 200
```

- Switch the corridor between **uncoordinated** and **green wave**
  mid-run; change design speed and re-coordinate on the fly.
- **Degrade any junction to flashing amber** and watch its queues grow
  in the GUI and on the panel's live queue bars; restore it through
  the audited HAL path. Manual override always wins.
- Feed traffic data via `--main-nb / --main-sb / --cross` (veh/h), or
  edit `sim/build_demand.py` for full control of mix and profiles.
- In the GUI, use the delay slider (top toolbar) to slow time down;
  right-click any junction to inspect its running phases. Headless
  mode (`--headless --step-delay 0.05`) works on servers.
- Panel port is 8100 by default — deliberately not 8000.

## Trip advisor and traveler app (`sccp/advisor/`, `/app`)

The traveler's side of the same system: enter start and destination,
get the best start time, then speed advice for the signals ahead.

```bash
python run_app.py        # http://localhost:8100/app  (traveler)
                         # http://localhost:8100/     (control room)
```

The app needs no roadside feed. The control plane already knows every
plan it pushed, so it can tell a phone when each signal will be green.
That knowledge is only valid while a junction runs the central plan:
degrade a junction (from the control room or the API) and the app
stops giving timing advice for it.

- `advisor/trip.py` — best start time. Matches the trip to a managed
  corridor, then scores every 5-minute slot with a delay model that
  carries the queue through the day (the jam outlasts the demand peak)
  and counts the trips it has already sent into each slot, so it does
  not send everyone to the same "best" time.
- `advisor/glosa.py` — speed advice. Hard rules: never above the speed
  limit, never an arrival that depends on beating the end of green,
  no advice for a junction whose timing is not known.
- `api/commuter.html` — the app: real road map, start-time result with
  a chart of all slots, drive screen with the advised speed. The drive
  is simulated by default; "Use GPS" uses the phone's position instead.
  Start (A) and destination (B) can be set four ways: tap the map (A
  then B in turn, or use a row's "Tap map" button), drag a pin, search a
  road or signal name (`/advisor/places`), or use your location (refused
  with a reason when it is outside the covered area). Each point shows
  its road name and distance from the blue corridor
  (`/advisor/locate`), and a trip that cannot be planned says why
  (too far from the corridor, points too close, no signal between).
  "Drive this trip" shows a live map: a car drives A -> the corridor ->
  B on the real roads (`access_path` / `egress_path` come from
  `RoadSubset.path`), signals on the map change colour with their
  published timing, the green trail shows where you have been, and the
  button "Follow the car / Whole map" switches the camera. The legs
  before and after the corridor are driven at a fixed 18 km/h; the
  corridor leg uses the speed advice and the real signal plans.
  Other vehicles are not simulated yet (see the roadmap in the chat:
  next step is replaying the SUMO twin at the hour's average flow).
- `tools/extract_roads.py` — cuts the roads around a corridor out of
  the full Bengaluru graphml into `cities/bengaluru/legacy/roads_blr_c1.json` (map and
  access-leg routing, no heavy dependencies at runtime).

### Green corridor, concept 1: a held green that moves down the road

A published window holds the corridor's green at every signal for
`length_s` (10 min in the demo), each signal opening later than the one
before by the travel time between them at the design speed:

    signal 1   07:30:00 ------------ 07:40:00
    signal 2   07:31:01 ------------ 07:41:01     (1 min away at 35 km/h)
    signal 3   07:31:33 ------------ 07:41:33

Anyone who joins inside the window and holds about the design speed
meets green at every signal. It is a schedule, not a prediction.

- `models/hold.py` `GreenHold`: the schedule. Its gate refuses a hold
  with no `approved_by`, longer than `SafetyEnvelope.max_hold_s`, or
  with windows closer than length + recovery (the cross street needs
  that gap to clear the queue). The advisor refuses unapproved holds.
- `engine/hold.py`: window arithmetic (`junction_windows`,
  `windows_at`, `speed_band`) and `cost()`, what the hold does to the
  cross streets (queue and clearing time, on placeholder demand).
- `advisor/trip.py`: slots that join inside a window cost no signal
  delay and no stops; `plan()` returns a `green_corridor` block (join
  window, departure window, per-signal table, speed band) and
  `windows_today`; `advise()` gives "hold 35 km/h, this signal is held
  green 07:18:46 to 07:28:46" instead of cycle advice while a window can
  be met.
- API: `/sites`, `/holds`, and every advisor endpoint takes `?site=`.
- Three demo routes (`sccp/demo.py` `SITES`): Murphy Rd to Old Madras
  Rd (7 signals), Chord Road (6), Hosur Road (4). Each has invented AM
  windows one way and PM windows the other way, marked DEMO ONLY.
  `tools/extract_roads.py <graphml> <out> 1200 <site_id>` cuts a
  route's road data; the chain search that found Chord and Hosur is in
  the git history of this change (200-950 m spacing along real road
  paths, 4+ signals).

Not done, on purpose or yet: nothing pushes a hold to a controller
(the HAL has no `schedule_hold`; a field adapter must keep its own
conflict monitor and drop out of the hold on any fault); the hold has
not been run in the SUMO twin; pedestrian crossings on the corridor
would wait the full window and need their own rule; cross-street demand
is a placeholder. Concepts 2 (ad-hoc entry plus speed advice only) and 3
(learned corridors) are not started.

### What the twin says (`python sim/run_advisor_experiment.py`)

**Best start time.** Demand ramps to 2,000 veh/h and back. The twin's
trip time ranges from 389 s (clear) to 737 s (25 minutes after the
peak began). The advisor's prediction per slot, after calibrating two
parameters against the twin, has a mean error of 22 s and ranks the
slots almost exactly as the twin does (rank correlation 0.97). With
default parameters the error is 58 s. An earlier version without
queue memory recommended the slot right after the peak, the worst
possible advice; the twin caught it.

**Speed advice.** 64 probe cars per direction, same traffic each run:

| mean per trip          | stops | zero-stop trips | drive time | fuel   |
|------------------------|------:|----------------:|-----------:|-------:|
| with the wave, unaided |  1.22 |            16 % |      391 s | 300 ml |
| + advised start second |  0.77 |            36 % |      384 s | 297 ml |
| + speed advice         |  0.42 |            72 % |      390 s | 302 ml |
| against the wave, unaided | 3.19 |           0 % |      412 s | 315 ml |
| + speed advice         |  0.16 |            84 % |      437 s | 329 ml |

Read this straight: speed advice removes most stops, but it does not
get anyone there sooner (against the wave it costs 6 %), and in this
model it does not save fuel. Waiting for the advised second moves the
wait from the red light to the doorstep (door-to-door 391 s to 398 s).
Other traffic slows by about 3 % behind advised cars. The minutes are
won by choosing the slot, not by the speed. Fuel uses SUMO's default
European petrol car, not an Indian fleet or two-wheelers.

### Placeholders in the advisor

- Demand by time of day is a synthetic double peak. The start time it
  recommends is only as good as the counts you feed it.
- The model is calibrated against the twin, not the street.
- One plan set runs all day, so the wave runs one way all day.
  Reversing it for the evening needs time-of-day plan switching.
- Three of the seven signals are tagged in OSM as signalized
  pedestrian crossings, not full junctions; all are modeled alike.
- Trips are matched to one corridor. A trip that does not use a
  managed corridor is declined, not guessed.
- Origin and destination are set on the map or by GPS; there is no
  place-name search yet.
- On a phone, browsers give GPS only over HTTPS (or on localhost).

## Operator console (`/console`)

The traffic team's tool. The commuter app only reads what the console
publishes.

    python run_app.py                    # port 8100
    python run_app.py --seed-published   # the four long demo corridors already live
    http://localhost:8100/console

**Define a corridor by clicking.** Choose New corridor, click the start
and the end. `network/pathbuilder.py` routes between them on the
major-road graph (`cities/bengaluru/data/roads.json.gz`), snaps the signals within
30 m of the path (`cities/bengaluru/data/signals.json`, from OpenStreetMap), and
lists them with true along-road distances. It flags what a held green
cannot do alone: **turns** (a through green does not serve a left or
right turn), **pedestrian crossings** (walkers wait the whole window),
**bends**, **road-name changes** and **long gaps**.
`tools/build_network_data.py` rebuilds both data files from the graphml.

**Schedule.** Per direction: opening times, hold length (the envelope
caps it, 15 min by default) and design speed. The safety gate runs as
you save, and says why it refuses (too long, windows too close).

**Cost to side streets.** `engine/preview.py` runs the same window with
and without the hold: a per-second queue at every signal, plus one probe
vehicle driving the whole corridor. It reports vehicle-hours saved on
the main road against vehicle-hours lost on side streets, the worst side
street and how long it takes to clear, and how the answer moves with
main-road demand. It is a queue model with placeholder demand, not SUMO.
With the default numbers a 10-minute hold on a 14 km corridor costs the
side streets several times what the main road saves, and only pays off
when the main road is close to capacity. That is the point of showing it
before approving.

**Approve and publish.** DRAFT, PREVIEWED, APPROVED, PUBLISHED, RETIRED
(`ops/store.py`). The approver cannot be the author; approval needs a
preview; editing sends it back to draft; every step goes to the
hash-chained audit log. Publishing registers the signals with the fleet,
rolls the plans out and makes the corridor a route in the commuter app
(`/app?site=<id>`).

**Start a green corridor now.** For an ambulance or VIP movement. Needs
a name and a reason, opens in one minute, is capped by the envelope,
refuses to overlap a scheduled window, ends on its own and can be
cancelled. It is in the console and the audit log, not yet in the
commuter app.

**Demo paths** (`ops/build.py`): Majestic to KR Puram, Marathahalli to
Majestic, Hebbal to Silk Board, Jayanagar to Hebbal (about 9 to 16 km,
22 to 35 signals). The schedules are invented and labelled demo.

### Checked in SUMO (`python sim/run_hold_experiment.py MAJ-KRP --main 1800`)

The same 14 km, 35-signal corridor and the same window, run in SUMO with
mixed traffic (two-wheelers, cars, autos, buses) and the hold driven
through `SumoController.schedule_hold`. Geometry is the twin's straight
road with true distances: no curves, no turn movements, no pedestrians.
One 10-minute window, vehicle-hours of delay, hold minus normal:

| Main-road demand | Main road (both ways) | Side streets | Net | Queue model said |
|---|---|---|---|---|
| 1,800 veh/h | -195 | +368 | **-174** | -573 |
| 1,200 veh/h | -114 | +367 | **-254** | -672 |

What it confirms: the hold is a net loss at these demands, and the worst
side-street queue is about right (87 vehicles in SUMO against 82 in the
model). What it corrects: the queue model overstates the side-street
cost (about 2x) and understates the main-road saving, so its break-even
point is too pessimistic. A probe vehicle holding 35 km/h took 31 min
against 38 min normally (1,200 veh/h), so the traveler wins even when
the city loses. Side-street demand (450 veh/h) is still a placeholder;
the result moves with it. Results: `sim/out_hold/results_main*.json`.

**Normal flow versus green corridor, side by side:** `/compare?c=MAJ-KRP`
(linked from the console). A browser replay of the SUMO run on the real
route: every simulated car as a dot (red when stopped), the probe car in
cyan, signals changing, a window of 1x to 20x speed, follow-the-car or
whole-route camera. The recording is `cities/bengaluru/replays/replay_MAJ-KRP.json.gz`;
regenerate or make one for another corridor with
`python sim/run_hold_experiment.py <ID> --record` (about 4 minutes).
"Normal" there is every signal on its own fixed plan with all offsets 0,
a pessimistic stand-in for today, not a measurement.

To watch it in SUMO's own windows: `python sim/run_hold_experiment.py MAJ-KRP --watch --speed 5`
opens two SUMO windows (normal on the left, hold on the right), skips
the warm-up, then plays at 1, 2, 5 or 10 times real time. The cyan car
is the probe holding 35 km/h; the view follows it.

### Not done on the console

- Nothing is pushed to a real controller (the HAL has no `schedule_hold`
  yet). The "fleet" is mock controllers.
- Corridors live in memory and are rebuilt at start-up. Persistence,
  user accounts and roles are next; today the name box is the identity.
- Signal positions are OSM and incomplete: expect missing and extra
  signals against the BTP inventory.
- The side-street and main-road demand are placeholders. The hold is checked in SUMO on one
  corridor only, on straight geometry.
- Turn movements get a flag, not a protected-turn phase.
- A route that does not use signals on its own road (the path leaves the
  main road) can show a `signal N` name instead of a cross street.

## Roadmap to deployable

1. ~~SUMO twin; evidence pack (vehicle-hours saved).~~ Done (v1).
2. Data ingestion: probe travel times + BMTC GPS → demand profiles.
3. Warrant analysis module over the full OSM network (IRC criteria) →
   "where signals are needed" report for BBMP/BTP.
4. First hardware adapter (target C-DAC CoSiCoSt interface used by
   BATCS, or the retrofit interface unit for legacy junctions).
5. Safety case document: hazard analysis, partitioning argument,
   degraded-mode verification — written the way avionics people write
   them, because that is the differentiator.
