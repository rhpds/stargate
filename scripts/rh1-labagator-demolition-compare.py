#!/usr/bin/env python3
"""Compare Labagator room sessions against Demolition teardown sessions.

Both APIs are cluster-internal, so each side is fetched through `oc exec` and
joined locally. Nothing is cached: every run is a fresh point-in-time read.

    ./rh1-labagator-demolition-compare.py            # human report
    ./rh1-labagator-demolition-compare.py --json     # machine report
    ./rh1-labagator-demolition-compare.py --no-babylon   # naming joins only

Join keys:

  1. Babylon identity (exact). On ocp-us-west-2, ResourceClaim labels carry
     `babylon.gpte.redhat.com/workshop-id`, which is the `workshop_url` path
     segment of a Demolition session, and `.../workshop-provision`, which
     points at a WorkshopProvision whose `labagator.redhat.com/*` labels are
     the Labagator (lab_code, event_id, session_date, session-start) tuple.
     `session-start` is UTC; Labagator's `start_time` is local, so that hop
     needs a -8 h conversion. The claim's `status.resourceHandle.name`
     (`guid-x`) is the sandbox namespace `sandbox-<x>-...`, which is how the
     asset is checked on the floor after the teardown claims to have run.

  2. Fallback, naming only: workspace token - the 5 characters after
     "event-" in Labagator's workshop_name are the trailing suffix of the
     Demolition session name.

  3. Fallback, naming only: schedule - Labagator (lab_code, session_date,
     start_time) against a Demolition name of the form
     <lab>-ev<NN>-<date>-<HH-MM>-<HH-MM>.

Anything else is unlinkable by name: Demolition carries no lab_code, event id
or timestamp, so its name is the only record it has. Babylon holds the key,
but deletes the Workshop and WorkshopProvision when a workshop is torn down,
so the exact join only covers the provisions that still exist.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import subprocess
import sys

LABAGATOR_NS = "labagator-prod"
DEMOLITION_NS = "demolition-prod"
STARGATE_API = ("stargate", "deploy/stargate-api", "api")
BABYLON = ("stargate", "deploy/stargate-babylon-worker", "babylon-worker")
SCHEDULER = ("stargate", "deploy/stargate-scheduler", "scheduler")
SANDBOX_CLUSTERS = [f"ocpv0{n}" for n in (1, 2, 3, 4, 6, 7, 8, 9)]

LAB_FETCH = r"""
import json, os, urllib.request
base = os.environ["STARGATE_LABAGATOR_URL"]
sessions = json.loads(urllib.request.urlopen(
    urllib.request.Request(base + "/room-sessions/?limit=500"), timeout=60).read())
sessions = sessions if isinstance(sessions, list) else sessions.get("results", [])
keep = ("id", "lab_code", "event_id", "session_date", "start_time", "status",
        "workshop_name", "floor_outcome_workshop_name", "floor_outcome_namespace",
        "floor_delete_outcome", "floor_as_gone", "floor_as_total",
        "deploy_complete", "destroy_initiated", "destroy_time_utc")
print(json.dumps([{k: s.get(k) for k in keep} for s in sessions]))
"""

DEMO_FETCH = r"""
import json, os, urllib.request
key = os.environ["DEMOLITION_INTEGRATION_API_KEY"]
req = urllib.request.Request("http://localhost:8000/api/v1/integration/sessions")
req.add_header("X-API-Key", key)
print(urllib.request.urlopen(req, timeout=60).read().decode())
"""

BABYLON_FETCH = r"""
import json, os, subprocess
env = dict(os.environ, KUBECONFIG="/opt/app-root/src/secrets/kubeconfig-ocp-us-west-2")
B = "babylon.gpte.redhat.com/"
L = "labagator.redhat.com/"
def get(kind):
    return json.loads(subprocess.check_output(
        ["oc", "get", kind, "-A", "-o", "json"], env=env))["items"]
provisions = []
for it in get("workshopprovisions"):
    m = it["metadata"]
    labels = m.get("labels") or {}
    provisions.append({
        "name": m["name"], "namespace": m["namespace"],
        "lab_code": labels.get(L + "lab-code"),
        "event_id": labels.get(L + "event-id"),
        "session_date": labels.get(L + "session-date"),
        "session_start": labels.get(L + "session-start"),
    })
claims = []
for it in get("resourceclaims"):
    m = it["metadata"]
    labels = m.get("labels") or {}
    status = it.get("status") or {}
    claims.append({
        "namespace": m["namespace"], "name": m["name"],
        "workshop_id": labels.get(B + "workshop-id"),
        "workshop_provision": labels.get(B + "workshop-provision"),
        "handle": (status.get("resourceHandle") or {}).get("name"),
        "ready": status.get("ready"),
        "lab_code": labels.get(L + "lab-code"),
        "event_id": labels.get(L + "event-id"),
        "session_date": labels.get(L + "session-date"),
        "session_start": labels.get(L + "session-start"),
    })
print(json.dumps({"provisions": provisions, "claims": claims}))
"""

ASSET_FETCH = r"""
for c in %s; do
  export KUBECONFIG=/opt/app-root/src/secrets/kubeconfig-$c
  oc get ns -o name 2>/dev/null | sed 's#namespace/##' | grep '^sandbox-' | sed "s#^#$c #"
done
""" % " ".join(SANDBOX_CLUSTERS)

SCHEDULE_RE = re.compile(
    r"^(?P<lab>[a-z0-9\-]+?)-ev(?P<ev>\d+)-(?P<date>\d{4}-\d{2}-\d{2})"
    r"-(?P<sh>\d{2})-(?P<sm>\d{2})-",
    re.I,
)
TOKEN_RE = re.compile(r"-\s*([a-z0-9]{5})\s*$")
LABNAME_RE = re.compile(r"\bevent-([a-z0-9]{5})\b")
LABCODE_RE = re.compile(r"\blb(\d{3,4}[a-z]?)\b", re.I)
WORKSHOP_URL_RE = re.compile(r"/workshop/([A-Za-z0-9]+)")

CONSISTENT = {("destroyed", "completed"), ("ready", "failed"), ("ready", "running"),
              ("deploying", "failed")}


def exec_python(target: tuple[str, str, str], code: str, timeout: int = 180) -> str:
    namespace, deployment, container = target
    cmd = ["oc", "-n", namespace, "exec", "-i", deployment, "-c", container,
           "--", "python3", "-c", code]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        sys.exit(f"fetch failed ({deployment}): {proc.stderr.strip()[:400]}")
    return proc.stdout


def fetch(labagator: bool) -> list[dict]:
    if labagator:
        return json.loads(exec_python(STARGATE_API, LAB_FETCH))
    cmd = ["oc", "exec", "-n", DEMOLITION_NS, "deploy/coordinator-api", "-c", "api",
           "--", "python3", "-c", DEMO_FETCH]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        sys.exit(f"fetch failed (demolition): {proc.stderr.strip()[:400]}")
    return json.loads(proc.stdout)


def fetch_babylon() -> dict:
    return json.loads(exec_python(BABYLON, BABYLON_FETCH, timeout=300))


def fetch_assets() -> dict[str, list[str]]:
    namespace, deployment, container = SCHEDULER
    cmd = ["oc", "-n", namespace, "exec", "-i", deployment, "-c", container,
           "--", "sh", "-c", ASSET_FETCH]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        sys.exit(f"fetch failed (sandbox namespaces): {proc.stderr.strip()[:400]}")
    found: dict[str, list[str]] = collections.defaultdict(list)
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            found[parts[1]].append(parts[0])
    return found


def schedule_key(name: str):
    match = SCHEDULE_RE.match(name or "")
    if not match:
        return None
    return (match.group("lab").upper(), match.group("date"),
            f"{match.group('sh')}:{match.group('sm')}")


def token_key(name: str):
    match = TOKEN_RE.search(name or "") or LABNAME_RE.search(name or "")
    return match.group(1) if match else None


def naming_family(name: str) -> str:
    if SCHEDULE_RE.match(name or ""):
        return "scheduled sweep"
    if " / " in (name or ""):
        return "event / workload"
    return "ad-hoc"


def utc_window_to_local(value: str | None) -> str | None:
    """WorkshopProvision `session-start` is UTC HHMM; Labagator's is local (UTC-8)."""
    if not value:
        return None
    digits = re.sub(r"\D", "", value).zfill(4)[:4]
    minutes = (int(digits[:2]) * 60 + int(digits[2:]) - 8 * 60) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def build_babylon(babylon: dict, lab_sessions: list[dict],
                  demo_sessions: list[dict], assets: dict[str, list[str]]) -> dict:
    provisions = babylon["provisions"]
    claims = babylon["claims"]

    lab_index: dict[tuple, list[dict]] = collections.defaultdict(list)
    for session in lab_sessions:
        lab_index[(session.get("lab_code"), str(session.get("event_id")),
                   session.get("session_date"),
                   (session.get("start_time") or "")[:5])].append(session)

    resolved = 0
    unresolved: list[tuple] = []
    for provision in provisions:
        if not provision.get("lab_code"):
            continue
        key = (provision["lab_code"], str(provision["event_id"]),
               provision["session_date"],
               utc_window_to_local(provision["session_start"]))
        if key in lab_index:
            resolved += 1
        else:
            unresolved.append(key)

    demo_by_wid: dict[str, list[dict]] = collections.defaultdict(list)
    for session in demo_sessions:
        match = WORKSHOP_URL_RE.search(session.get("workshop_url") or "")
        if match:
            demo_by_wid[match.group(1)].append(session)

    by_wid: dict[str, list[dict]] = collections.defaultdict(list)
    for claim in claims:
        if claim.get("workshop_id"):
            by_wid[claim["workshop_id"]].append(claim)

    per_session = []
    aggregate: dict[str, dict[str, int]] = collections.defaultdict(
        lambda: {"sessions": 0, "assets": 0, "present": 0})
    for wid, wid_claims in by_wid.items():
        sessions = demo_by_wid.get(wid) or []
        if not sessions:
            continue
        resolved_assets = []
        for claim in wid_claims:
            handle = (claim.get("handle") or "").replace("guid-", "")
            if not handle:
                continue
            live = [ns for ns in assets if f"-{handle}-" in ns]
            resolved_assets.append((handle, live))
        total = len(resolved_assets)
        present = sum(1 for _, live in resolved_assets if live)
        for session in sessions:
            status = session.get("status") or "unknown"
            aggregate[status]["sessions"] += 1
            aggregate[status]["assets"] += total
            aggregate[status]["present"] += present
        per_session.append({
            "workshop_id": wid,
            "status": sessions[0].get("status"),
            "name": sessions[0].get("name"),
            "assets": total,
            "present": present,
            "namespaces": sorted({ns for _, live in resolved_assets for ns in live}),
        })

    return {
        "provisions": len(provisions),
        "provisions_labelled": sum(1 for p in provisions if p.get("lab_code")),
        "claims": len(claims),
        "claims_with_provision": sum(1 for c in claims if c.get("workshop_provision")),
        "workshop_ids": len(by_wid),
        "provision_join_resolved": resolved,
        "provision_join_unresolved": len(unresolved),
        "demolition_with_workshop_id": sum(
            1 for d in demo_sessions if WORKSHOP_URL_RE.search(d.get("workshop_url") or "")),
        "linked_sessions": sum(1 for row in per_session),
        "assets": {
            "sessions": sum(1 for row in per_session),
            "total": sum(aggregate[s]["assets"] for s in aggregate),
            "present": sum(aggregate[s]["present"] for s in aggregate),
        },
        "by_status": {status: dict(values) for status, values in sorted(aggregate.items())},
        "per_session": sorted(per_session,
                              key=lambda row: (row["status"] or "", row["workshop_id"])),
    }


def build(lab_sessions: list[dict], demo_sessions: list[dict],
          babylon: dict | None = None,
          assets: dict[str, list[str]] | None = None) -> dict:
    by_token: dict[str, list[dict]] = collections.defaultdict(list)
    by_schedule: dict[tuple, dict] = {}
    for session in lab_sessions:
        for field in ("workshop_name", "floor_outcome_workshop_name"):
            match = LABNAME_RE.search(session.get(field) or "")
            if match:
                by_token[match.group(1)].append(session)
        by_schedule[(session["lab_code"].upper(), session["session_date"],
                     (session.get("start_time") or "")[:5])] = session

    pairs: dict[int, tuple[dict, dict, str]] = {}
    for demo in demo_sessions:
        name = demo.get("name") or ""
        lab = None
        how = None
        key = token_key(name)
        if key and key in by_token:
            lab, how = by_token[key][0], "workspace token"
        if lab is None:
            skey = schedule_key(name)
            if skey and skey in by_schedule:
                lab, how = by_schedule[skey], "lab+date+window"
        if lab is not None:
            pairs[demo["id"]] = (demo, lab, how)

    matrix = collections.Counter(
        (lab["status"], demo["status"]) for demo, lab, _ in pairs.values()
    )
    verdict = {"consistent": 0, "contradictory": 0, "unresolved": 0}
    for (lab_status, demo_status), count in matrix.items():
        if (lab_status, demo_status) in CONSISTENT:
            verdict["consistent"] += count
        elif demo_status == "unknown":
            verdict["unresolved"] += count
        else:
            verdict["contradictory"] += count

    sweeps = [d for d in demo_sessions if SCHEDULE_RE.match(d.get("name") or "")]
    silent = 0
    for demo in sweeps:
        if demo["status"] != "failed":
            continue
        lab = pairs.get(demo["id"], (None, None, None))[1]
        if lab is not None and lab.get("floor_delete_outcome") == "deleted":
            silent += 1
    no_steps = sum(
        1 for demo in demo_sessions
        if demo["status"] == "failed"
        and ((demo.get("last_result") or {}).get("steps_passed") or 0) == 0
    )
    return {
        "lab_sessions": len(lab_sessions),
        "demo_sessions": len(demo_sessions),
        "naming": dict(collections.Counter(naming_family(d.get("name") or "")
                                           for d in demo_sessions)),
        "demo_with_lab_code": sum(1 for d in demo_sessions if LABCODE_RE.search(d.get("name") or "")),
        "demo_status": dict(collections.Counter(d["status"] for d in demo_sessions)),
        "lab_status": dict(collections.Counter(s["status"] for s in lab_sessions)),
        "linked": len(pairs),
        "linked_by": dict(collections.Counter(h for _, _, h in pairs.values())),
        "lab_sessions_covered": len({lab["id"] for _, lab, _ in pairs.values()}),
        "matrix": {f"{a} -> {b}": n for (a, b), n in sorted(matrix.items(), key=lambda kv: -kv[1])},
        "verdict": verdict,
        "sweeps": dict(collections.Counter(d["status"] for d in sweeps)),
        "sweep_failed_recorded_deleted": silent,
        "demo_failed_with_no_passed_step": no_steps,
        "demo_no_timestamp": all(
            not any(k in d for k in ("created_at", "started_at", "finished_at", "updated_at"))
            for d in demo_sessions
        ),
        "babylon": (build_babylon(babylon, lab_sessions, demo_sessions, assets or {})
                    if babylon else None),
    }


def report(result: dict) -> None:
    total = result["demo_sessions"]
    linked = result["linked"]
    verdict = result["verdict"]
    contradictions = verdict["contradictory"]

    print("Labagator vs Demolition")
    print(f"  labagator sessions {result['lab_sessions']}   "
          f"demolition sessions {total}")

    print("\nDemolition naming")
    for family, count in sorted(result["naming"].items(), key=lambda kv: -kv[1]):
        print(f"  {family:<16} {count:4d}")
    print(f"  named after a lab {result['demo_with_lab_code']:4d} of {total}")

    print("\nDemolition status")
    for status, count in sorted(result["demo_status"].items(), key=lambda kv: -kv[1]):
        print(f"  {status:<10} {count:4d}")
    print(f"  failed sessions that passed no step at all: "
          f"{result['demo_failed_with_no_passed_step']}")

    print("\nJoin")
    print(f"  linked {linked} of {total} ({linked / total:.0%})")
    for how, count in sorted(result["linked_by"].items(), key=lambda kv: -kv[1]):
        print(f"    {how:<18} {count:4d}")
    print(f"  covers {result['lab_sessions_covered']} of {result['lab_sessions']} "
          f"labagator sessions")

    print("\nAgreement on linked pairs")
    for pair, count in result["matrix"].items():
        print(f"  {count:4d}  {pair}")
    print(f"  consistent {verdict['consistent']}   contradictory {contradictions}   "
          f"unresolved {verdict['unresolved']}")

    print("\nScheduled sweeps")
    for status, count in sorted(result["sweeps"].items(), key=lambda kv: -kv[1]):
        print(f"  {status:<10} {count:4d}")
    print(f"  failed sweep teardowns that labagator records as deleted: "
          f"{result['sweep_failed_recorded_deleted']}")

    if result["demo_no_timestamp"]:
        print("\nDemolition payload carries no timestamp on any session.")

    babylon = result.get("babylon")
    if not babylon:
        return
    print("\nBabylon identity chain (ocp-us-west-2)")
    print(f"  workshopprovisions {babylon['provisions']:4d}   "
          f"with labagator labels {babylon['provisions_labelled']:4d}")
    print(f"  resourceclaims    {babylon['claims']:4d}   "
          f"with workshop-provision {babylon['claims_with_provision']:4d}")
    print(f"  distinct workshop-ids {babylon['workshop_ids']}")
    print(f"  provisions resolved to one labagator session: "
          f"{babylon['provision_join_resolved']} of {babylon['provisions_labelled']}"
          + (f" (unresolved {babylon['provision_join_unresolved']})"
             if babylon["provision_join_unresolved"] else ""))
    print(f"  demolition sessions carrying a workshop-id: "
          f"{babylon['demolition_with_workshop_id']} of {result['demo_sessions']}")
    print(f"  sessions joined exactly: {babylon['linked_sessions']}")

    print("\nAssets behind the exactly-joined sessions")
    print(f"  {'status':<12} {'sessions':>8} {'assets':>7} {'present':>7}")
    for status, values in babylon["by_status"].items():
        print(f"  {status:<12} {values['sessions']:8d} {values['assets']:7d} "
              f"{values['present']:7d}")
    total = babylon["assets"]
    share = total["present"] / total["total"] if total["total"] else 0
    print(f"  {'total':<12} {total['sessions']:8d} {total['total']:7d} "
          f"{total['present']:7d}   ({share:.0%} still present)")

    print("\nPer session, if the count is not zero")
    for row in babylon["per_session"]:
        print(f"  {row['workshop_id']:<8} {str(row['status']):<10} "
              f"assets {row['assets']:4d}  present {row['present']:4d}  "
              f"{(row['name'] or '')[:48]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the result as JSON")
    parser.add_argument("--no-babylon", action="store_true",
                        help="skip the Babylon identity join and the asset check")
    args = parser.parse_args()

    lab_sessions = fetch(labagator=True)
    demo_sessions = fetch(labagator=False)
    if args.no_babylon:
        result = build(lab_sessions, demo_sessions)
    else:
        result = build(lab_sessions, demo_sessions,
                       babylon=fetch_babylon(), assets=fetch_assets())
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        report(result)


if __name__ == "__main__":
    main()
