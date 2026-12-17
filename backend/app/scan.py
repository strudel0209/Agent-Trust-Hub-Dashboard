"""Scans the configured Foundry project from the command line, without starting the dashboard.

  python -m app.scan           summary of every agent version and which sources answered
  python -m app.scan --projects  list visible Foundry projects without reading agents
  python -m app.scan --raw     also prints the first agent version exactly as Foundry returns it
                               (use it to check field names such as instance_identity)
"""
from __future__ import annotations

import json
import sys
from time import perf_counter

from .auth import User, user_credential
from .catalog import build_catalog
from .config import settings
from .sources.azure_rm import foundry_projects
from .sources.live import LiveSources


def main() -> int:
    if settings.auth_mode != "off":
        print("For a private read-only CLI scan, run AUTH_MODE=off python -m app.scan. The CLI has no dashboard user assertion.")
        return 1
    user = User(name="scan", oid="scan")
    if "--projects" in sys.argv:
        start = perf_counter()
        projects = foundry_projects(user_credential(user))
        print(json.dumps(projects, indent=2))
        print(f"{len(projects)} Foundry projects in {perf_counter() - start:.2f}s", file=sys.stderr)
        return 0
    if not settings.foundry_project_endpoint:
        print("Set FOUNDRY_PROJECT_ENDPOINT in .env first.")
        return 1
    src = LiveSources(user)
    print(f"Project: {settings.foundry_project_endpoint}\n")

    start = perf_counter()
    versions = src.agent_versions()
    if "--raw" in sys.argv:
        print(f"{len(versions)} versions returned. First one, as returned:\n")
        print(json.dumps(versions[0][1] if versions else {}, indent=2, default=str)[:6000])
        print()

    catalog = build_catalog(src, versions=versions)
    elapsed = perf_counter() - start
    print(f"{'Agent':32} {'Ver':>4} {'Kind':8} {'Model':16} {'Identity':38} {'Guardrail':10} Findings")
    for a in catalog["agents"]:
        print(f"{a['name'][:32]:32} {a['version']:>4} {str(a['kind'])[:8]:8} {str(a['model'])[:16]:16} "
              f"{str(a['identity']['object_id'] or '-'):38} {a['guardrail']['state']:10} {len(a['findings'])}")
    print("\nSources:")
    for s in catalog["sources"]:
        print(f"  {s['state']:8} {s['label']}" + (f"  ({s['detail']})" if s["detail"] else ""))
    print(f"\nScan: {elapsed:.2f}s total (source times overlap)")
    for key, seconds in sorted(src.timings.items()):
        print(f"  {key}: {seconds:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
