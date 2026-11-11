#!/usr/bin/env python3
"""Live Mojaloop hub smoke test.

Performs the minimum viable interop handshake against a real (or lab) hub:
  1. GET party lookup for a known MSISDN via the hub
  2. Report hub reachability, TLS validity and JWS signing readiness

Usage:
  MOJALOOP_HUB_URL=https://hub.lab.example MOJALOOP_DFSP_ID=neobank \
  TEST_MSISDN=2348012345678 python3 scripts/mojaloop_smoke_test.py

Exits 0 when the hub answers (even with a party-not-found — reachability is
the gate), 1 on transport/TLS failure.
"""
import os
import sys


def main() -> int:
    hub_url = os.getenv("MOJALOOP_HUB_URL")
    if not hub_url:
        print("SKIP: MOJALOOP_HUB_URL not set — nothing to test against")
        return 0
    dfsp_id = os.getenv("MOJALOOP_DFSP_ID", "neobank")
    msisdn = os.getenv("TEST_MSISDN", "2348012345678")

    import httpx  # local import so --help works without deps
    from app.services.mojaloop_dfsp_service import MojaloopDFSPService  # noqa

    svc = MojaloopDFSPService()
    results = {}

    # JWS signing readiness
    try:
        sig = svc.security.sign_request({"ping": "pong"}, {})
        results["jws_signing"] = bool(sig)
    except Exception as exc:
        results["jws_signing"] = f"FAILED: {exc}"

    # mTLS config presence
    try:
        mtls = svc.security.get_mtls_config()
        results["mtls_material"] = bool(mtls)
    except Exception as exc:
        results["mtls_material"] = f"FAILED: {exc}"

    # Hub reachability: party lookup (404/not-found still proves the pipe)
    url = f"{hub_url.rstrip('/')}/parties/MSISDN/{msisdn}"
    try:
        headers = {
            "Accept": "application/vnd.interoperability.parties+json;version=1.0",
            "FSPIOP-Source": dfsp_id,
        }
        resp = httpx.get(url, headers=headers, timeout=10.0, verify=True)
        results["hub_reachable"] = True
        results["party_lookup_status"] = resp.status_code
    except Exception as exc:
        results["hub_reachable"] = False
        results["hub_error"] = str(exc)

    print("Mojaloop smoke test results:")
    for k, v in results.items():
        print(f"  {k}: {v}")

    ok = results.get("hub_reachable") is True
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
