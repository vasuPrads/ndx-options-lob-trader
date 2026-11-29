"""Order-path smoke test on the IBKR PAPER session (uses the same gateway code as the trader).

Places ONE non-fillable order - BUY 1 option contract, LIMIT $0.01 - waits for IB to
acknowledge it, cancels it, and confirms the cancel. Nothing can fill at one cent.

    python scripts/ib_order_smoke_test.py [--symbol NVDA] [--port 4002]
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trader.config import Config  # noqa: E402
from trader.ib_gateway import IBGateway  # noqa: E402
from trader.models import OrderReq  # noqa: E402


# IB sends these as "errors" but they are notices, not failures:
#   399 = order warning (e.g. "won't be placed until the market opens"), 202 = order cancelled notice.
INFO_CODES = {399, 202}


def wait_for(gw, oid, statuses, timeout):
    """Wait for a status in `statuses` or a real error. Informational notices are recorded but skipped."""
    end, seen = time.time() + timeout, []
    while time.time() < end:
        try:
            ev = gw.events.get(timeout=0.2)
        except Exception:  # noqa: BLE001
            continue
        if ev.oid != oid:
            continue
        seen.append((ev.kind, ev.status, ev.code, ev.msg))
        if ev.kind == "error" and ev.code in INFO_CODES:
            continue
        if ev.kind == "error" or (ev.kind == "status" and ev.status in statuses):
            return ev, seen
    return None, seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="NVDA")
    ap.add_argument("--port", type=int)
    ap.add_argument("--client-id", type=int, default=18)
    a = ap.parse_args()

    cfg = Config(mode="ib", symbols=[a.symbol], client_id=a.client_id)
    gw = IBGateway(cfg, a.port)
    gw.start()
    st = gw.status()
    print("gateway:", st)
    if not st["connected"]:
        print("FAIL: not connected -", st["message"])
        return 1
    try:
        for _ in range(100):  # wait up to 10s for a spot price
            q = gw.underlying.get(a.symbol)
            if q and q.mid > 0:
                break
            time.sleep(0.1)
        else:
            print("FAIL: no underlying price")
            return 1
        print(f"{a.symbol} spot ~ {q.mid}")
        specs = gw.resolve_options(a.symbol, q.mid)
        calls = sorted((s for s in specs if s.right == "C"), key=lambda s: abs(s.strike - q.mid))
        if not calls:
            print("FAIL: no option contracts resolved")
            return 1
        spec = calls[0]
        print("contract:", spec.label, "conId", spec.con_id, "minTick", spec.min_tick)

        oid = gw.next_oid()
        gw.place(OrderReq(oid, spec, "BUY", 1, 0.01, "smoke-test"))
        print(f"placed order {oid}: BUY 1 {spec.label} LMT 0.01")
        ev, seen = wait_for(gw, oid, {"Submitted", "PreSubmitted", "Cancelled", "Inactive"}, 10)
        print("ack:", seen)
        if ev is None or ev.kind == "error" or ev.status in ("Cancelled", "Inactive"):
            print("FAIL: order not accepted")
            gw.cancel(oid)
            return 1
        gw.cancel(oid)
        ev, seen = wait_for(gw, oid, {"Cancelled", "ApiCancelled"}, 10)
        print("cancel:", seen)
        ok = ev is not None and ev.kind == "status" and ev.status in ("Cancelled", "ApiCancelled")
        print("PASS: order accepted and cancelled" if ok else
              "FAIL: no 'Cancelled' status from IB - the order may still be live; check Gateway and cancel manually")
        return 0 if ok else 1
    finally:
        time.sleep(0.5)
        gw.stop()


if __name__ == "__main__":
    sys.exit(main())
