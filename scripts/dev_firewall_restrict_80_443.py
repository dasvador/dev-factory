#!/usr/bin/env python3
"""Restrict dev shared instance (jang2su-dev) ports 80/443 to VPN-only.

WHY: For dev custom HTTPS domains we bring up Traefik on the shared dev box,
but dev must stay non-public. With DNS-01 certs (no public port needed), we
restrict BOTH 80 and 443 to the same private CIDRs the dev app ports already
use (VPN + alpha NAT). Everything else is left exactly as-is.

SAFE BY CONSTRUCTION: the desired rule set is derived from the *current* live
rules — every existing port range is preserved verbatim; only 80/443 cidrs are
swapped. This makes it impossible to accidentally drop 22 / 3001-3299 (p80=3080)
/ 9000-9299 / 5000-5499.

Usage:
    AWS_PROFILE=factory python3 scripts/dev_firewall_restrict_80_443.py          # dry-run (prints diff, NO change)
    AWS_PROFILE=factory python3 scripts/dev_firewall_restrict_80_443.py --apply  # apply (tomorrow, after approval)
"""

import os
import sys
import json

import boto3

REGION = "ap-northeast-1"
INSTANCE = "jang2su-dev"

# VPN egress + alpha factory NAT — identical to the existing 3001-3299 policy.
PRIVATE_CIDRS = ["3.112.4.48/32", "35.72.190.36/32"]

# Ports to privatize (currently 0.0.0.0/0).
TARGET_PORTS = {(80, 80), (443, 443)}


def _client():
    profile = os.environ.get("AWS_PROFILE")
    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    return session.client("lightsail", region_name=REGION)


def _to_portinfos(port_states):
    out = []
    for ps in port_states:
        out.append({
            "fromPort": ps["fromPort"],
            "toPort": ps["toPort"],
            "protocol": ps["protocol"],
            "cidrs": ps.get("cidrs", []),
            "ipv6Cidrs": ps.get("ipv6Cidrs", []),
            "cidrListAliases": ps.get("cidrListAliases", []),
        })
    return out


def main():
    apply = "--apply" in sys.argv
    c = _client()

    # --restore <file>: re-apply a saved backup verbatim (rollback path)
    if "--restore" in sys.argv:
        path = sys.argv[sys.argv.index("--restore") + 1]
        saved = json.load(open(path))
        infos = _to_portinfos(saved)
        print(f"Restoring {len(infos)} rules from {path} ...")
        for i in infos:
            print(f"  {i['fromPort']}-{i['toPort']}/{i['protocol']} cidrs={i['cidrs']}")
        c.put_instance_public_ports(instanceName=INSTANCE, portInfos=infos)
        print("Restored.")
        return

    current = c.get_instance_port_states(instanceName=INSTANCE)["portStates"]

    desired = []
    changes = []
    for ps in current:
        key = (ps["fromPort"], ps["toPort"])
        info = {
            "fromPort": ps["fromPort"],
            "toPort": ps["toPort"],
            "protocol": ps["protocol"],
            "cidrs": ps.get("cidrs", []),
            "ipv6Cidrs": ps.get("ipv6Cidrs", []),
            "cidrListAliases": ps.get("cidrListAliases", []),
        }
        if key in TARGET_PORTS:
            old = (info["cidrs"], info["ipv6Cidrs"])
            info["cidrs"] = list(PRIVATE_CIDRS)
            info["ipv6Cidrs"] = []  # drop public IPv6 too
            changes.append((key, old, (info["cidrs"], info["ipv6Cidrs"])))
        desired.append(info)

    print(f"=== {INSTANCE} firewall — current vs desired ===")
    for info in desired:
        rng = f"{info['fromPort']}-{info['toPort']}/{info['protocol']}"
        mark = "  <== CHANGED" if (info["fromPort"], info["toPort"]) in TARGET_PORTS else ""
        print(f"  {rng:14} cidrs={info['cidrs']} ipv6={info['ipv6Cidrs']}{mark}")

    print("\n=== diff ===")
    if not changes:
        print("  (no 80/443 rule found to change — already restricted?)")
    for key, old, new in changes:
        print(f"  {key[0]}-{key[1]}: cidrs {old[0]} -> {new[0]} | ipv6 {old[1]} -> {new[1]}")

    if not apply:
        print("\nDRY-RUN only. Re-run with --apply to write (full rule set is replaced atomically).")
        return

    # Backup current state before applying (rollback source)
    import time
    bak = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       f".fw_backup_{INSTANCE}_{int(time.time())}.json")
    with open(bak, "w") as f:
        json.dump(current, f, indent=2, default=str)
    print(f"\nBackup of current rules saved: {bak}")
    print(f"  Rollback: python3 {os.path.basename(__file__)} --restore {bak}")

    print("\nApplying put_instance_public_ports ...")
    c.put_instance_public_ports(instanceName=INSTANCE, portInfos=desired)
    print("Applied. Verify dev app direct ports (e.g. 3080/3206) still reachable from VPN.")


if __name__ == "__main__":
    main()
