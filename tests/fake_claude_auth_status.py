"""A fake `claude auth status` for the lease-renewal billing tests.

argv: <scenario.json> auth status

Prints the status fields Claude Code 2.1.332 prints for a claude.ai Max login (loggedIn, authMethod, apiProvider,
subscriptionType; no account fields) and exits 0, like the real CLI; the scenario's optional `status` object replaces
those fields. While the scenario's `slow_flag` file exists it first sleeps `delay` seconds: a stand-in for a heavily
loaded host on which every fresh probe is slow. Each call appends one line to the scenario's `calls` file, so a test
can count fresh probes.
"""
import json
import os
import sys
import time

with open(sys.argv[1], encoding="utf-8") as fh:
    scenario = json.load(fh)
if sys.argv[2:4] != ["auth", "status"]:
    sys.exit(2)
with open(scenario["calls"], "a", encoding="utf-8") as fh:
    fh.write("%.3f\n" % time.time())
if os.path.exists(scenario["slow_flag"]):
    time.sleep(scenario["delay"])
print(json.dumps(scenario.get("status") or {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                                            "subscriptionType": "max"}, indent=2))
