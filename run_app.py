"""Start the commuter app and the ops board on the three demo routes.

    python run_app.py            ->  http://localhost:8100/app   (traveler)
                                     http://localhost:8100/      (control room)
                                     http://localhost:8100/console  (operator console)

Port 8100 on purpose: 8000 is where Django lives.
"""
import argparse
import os
import sys

# The city pack is chosen before the app module loads, because the app builds
# its safety limits from it at import time.
for _i, _a in enumerate(sys.argv):
    if _a == "--city" and _i + 1 < len(sys.argv):
        os.environ["SCCP_CITY"] = sys.argv[_i + 1]
    elif _a.startswith("--city="):
        os.environ["SCCP_CITY"] = _a.split("=", 1)[1]

import uvicorn

from sccp.api import app as api
from sccp.demo import build_sites
from sccp.hal import MockController


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--host", default="127.0.0.1",
                    help="use 0.0.0.0 to open it to phones on your network")
    ap.add_argument("--seed-published", action="store_true",
                    help="publish the four long demo corridors on start "
                         "(DEMO approver); default leaves them previewed "
                         "so the approval flow can be shown")
    ap.add_argument("--no-long-demo", action="store_true",
                    help="skip the four long corridors")
    ap.add_argument("--city", default=None,
                    help="city pack: an id under cities/ or a folder path "
                         "(default: bengaluru, or $SCCP_CITY)")
    args = ap.parse_args()

    from sccp.city import get_city
    city = get_city()
    print(f"city pack: {city.name} ({city.id})")
    sites = build_sites() if city.legacy_demo_sites else {}
    for n, (sid, (corridor, plans, _window, advisor)) in enumerate(
            sites.items()):
        for j in corridor.junctions:
            api.fleet.register(MockController(j.junction_id))
        results = api.fleet.rollout(list(plans.values()), actor="run_app")
        assert all(r.ok for r in results)
        api.configure_advisor(advisor, default=n == 0)

    if not args.no_long_demo and city.demo_paths:
        from sccp.ops.build import seed_demo
        seed_demo(api.store, published=args.seed_published)
    print(f"operator console -> http://localhost:{args.port}/console")
    print(f"traveler app  -> http://localhost:{args.port}/app")
    print(f"control room  -> http://localhost:{args.port}/")
    uvicorn.run(api.app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
