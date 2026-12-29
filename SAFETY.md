# Safety notice

SCCP is research and demonstration software. **It is not certified and must
not be connected to signals that control real traffic** unless the
organisation responsible for those signals has done its own hazard
analysis, testing and approval.

What the software does to help:

* It sends validated timing plans, never lamp states. The field controller
  must keep its own safety kernel (conflict monitor, minimum green, amber,
  all-red, watchdog). Adapters for hardware without one are refused.
* Plans are checked against safety limits that **you** supply.
* A held-green corridor needs a named approver different from its author.
* Every change is recorded in a hash-chained audit log.

What it does not do:

* It does not know your authority's rules. The shipped limits are
  placeholders. Confirming them is a human act.
* It has no sign-in. The name typed in the console is the only identity.
* Turn movements, pedestrian phases and flyovers are not modelled.
* The traffic-effect numbers come from a simple queue model and one SUMO
  check on a straight road. They are estimates, not measurements of any
  city.
* The simulator "normal" baseline is a stand-in, not observed traffic.

The software is provided as is, without warranty (see `LICENSE`).
If you find a safety problem, open an issue marked `safety`.
