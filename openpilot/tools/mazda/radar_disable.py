#!/usr/bin/env python3
"""Check whether the radar can be silenced over UDS, and which CAN IDs stop with it.

Two methods: holding the radar in the programming session (default), or communication control.
Run on the device with the car parked, MRCC off, ignition on for at least a minute and openpilot
stopped. THIS DISABLES AEB AND MRCC while the radar is silent. The radar is released again before
the script exits.
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from subprocess import CalledProcessError, check_output

TESTER_PRESENT = b"\x3e\x00"
TESTER_PRESENT_QUIET = b"\x3e\x80"  # no response requested
PROGRAMMING_SESSION = b"\x10\x02"
EXTENDED_SESSION = b"\x10\x03"
DEFAULT_SESSION = b"\x10\x01"
# communication control of normal messages: (name, request)
DISABLE_REQUESTS = [("disable tx", b"\x28\x01\x01"), ("disable rx and tx", b"\x28\x03\x01")]
ENABLE_REQUEST = b"\x28\x00\x01"

NRC = {0x10: "general reject", 0x11: "service not supported", 0x12: "sub-function not supported",
       0x13: "invalid length or format", 0x22: "conditions not correct", 0x31: "request out of range",
       0x33: "security access denied", 0x7e: "sub-function not supported in active session",
       0x7f: "service not supported in active session"}

CRZ_INFO = 0x21b
CRZ_CTRL = 0x21c
ENGINE_DATA = 0x202
TESTER_PRESENT_INTERVAL = 2.  # s, well inside the usual 5 s session timeout
TESTER_PRESENT_QUIET_INTERVAL = 0.5  # s, in the programming session
HEARTBEAT_INTERVAL = 0.5  # s, the panda leaves its safety mode without it
SETTLE_TIME = 0.5  # s, between a positive response and the start of a measurement
MIN_RATE = 0.5  # Hz, slower messages can't be judged in a short window
STOPPED_RATIO = 0.1  # stopped: below this fraction of the baseline rate
MIN_CHANGED_RATE = 5.  # Hz, the rate of slower messages is too noisy to call a change
SESSION_TIMEOUT_WAIT = 6.  # s to wait for the radar to leave the session on its own
RECOVERY_WINDOW = 4.  # s


def describe(resp: bytes | None) -> str:
  if resp is None:
    return "no response"
  if resp[0] == 0x7f and len(resp) >= 3:
    return f"negative: {NRC.get(resp[2], 'unknown')} ({resp.hex(' ')})"
  return f"positive ({resp.hex(' ')})"


def positive(resp: bytes | None) -> bool:
  return resp is not None and resp[0] != 0x7f


class Tester:
  """Sends single frame UDS requests and counts everything else received on the bus meanwhile."""

  def __init__(self, panda, bus: int, addr: int):
    self.panda = panda
    self.bus = bus
    self.tx_addr = addr
    self.rx_addr = addr + 8
    self.counts: Counter | None = None
    self.last: dict[int, bytes] = {}
    self.responses: list[bytes] = []
    self.last_heartbeat = 0.

  def pump(self, duration: float, until_response: bool = False) -> None:
    end = time.monotonic() + duration
    while time.monotonic() < end:
      now = time.monotonic()
      if now - self.last_heartbeat > HEARTBEAT_INTERVAL:
        self.panda.send_heartbeat(engaged=False)
        self.last_heartbeat = now

      msgs = self.panda.can_recv()
      for addr, dat, bus in msgs:
        if bus != self.bus:
          continue
        if addr == self.rx_addr:
          # single frames only, all the responses used here fit in one
          if len(dat) and dat[0] >> 4 == 0 and 0 < dat[0] <= len(dat) - 1:
            self.responses.append(bytes(dat[1:1 + dat[0]]))
        else:
          self.last[addr] = bytes(dat)
          if self.counts is not None:
            self.counts[addr] += 1
      if until_response and self.responses:
        return
      if not msgs:
        time.sleep(0.002)

  def send(self, req: bytes) -> None:
    self.panda.can_send(self.tx_addr, (bytes([len(req)]) + req).ljust(8, b"\x00"), self.bus)

  def request(self, req: bytes, timeout: float = 1.) -> bytes | None:
    self.responses.clear()
    self.send(req)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
      self.pump(end - time.monotonic(), until_response=True)
      while self.responses:
        resp = self.responses.pop(0)
        if resp[0] == 0x7f and len(resp) >= 3 and resp[1] == req[0] and resp[2] == 0x78:
          end = time.monotonic() + 5.  # response pending
        elif resp[0] == req[0] + 0x40 or (resp[0] == 0x7f and len(resp) >= 2 and resp[1] == req[0]):
          return resp
    return None

  def measure(self, duration: float, keep_session: bool = False, quiet: bool = False) -> tuple[dict[int, float], list[str]]:
    """Message rate in Hz per CAN ID. With keep_session, Tester Present is sent throughout."""
    self.counts = Counter()
    presents = []
    start = time.monotonic()
    while (left := duration - (time.monotonic() - start)) > 0:
      if keep_session and quiet:
        self.send(TESTER_PRESENT_QUIET)
        self.pump(min(left, TESTER_PRESENT_QUIET_INTERVAL))
      elif keep_session:
        presents.append(describe(self.request(TESTER_PRESENT, timeout=0.5)))
        self.pump(min(left, TESTER_PRESENT_INTERVAL - 0.5))
      else:
        self.pump(left)
    elapsed = time.monotonic() - start
    counts, self.counts = self.counts, None
    return {addr: n / elapsed for addr, n in counts.items()}, presents


def message_names() -> dict[int, str]:
  try:
    from opendbc.can.dbc import DBC
    return {addr: msg.name for addr, msg in DBC("mazda_2017").msgs.items()}
  except Exception:
    return {}


def print_rates(title: str, addrs, names, columns: list[tuple[str, dict[int, float]]]) -> None:
  print(f"\n{title}")
  if not addrs:
    print("  (none)")
    return
  print(f"  {'ID':<7}{'name':<22}" + "".join(f"{label:>12}" for label, _ in columns))
  for addr in sorted(addrs):
    print(f"  {hex(addr):<7}{names.get(addr, ''):<22}" + "".join(f"{rates.get(addr, 0.):>9.1f} Hz" for _, rates in columns))


def release(tester: Tester, result: dict, baseline: dict[int, float], step, programming: bool) -> None:
  """Give the radar back, also after Ctrl-C. Reports whether it returns once Tester Present stops."""
  # after Ctrl-C during the hold nothing was judged yet, expect at least CRZ_INFO back
  stopped = [int(a, 16) for a in result.get("stopped", [hex(CRZ_INFO)] if "disabled_by" in result else [])]

  def missing(rates: dict[int, float]) -> list[str]:
    return [hex(a) for a in stopped if rates.get(a, 0.) < 0.5 * baseline[a]]

  if stopped:
    print(f"\nwaiting {SESSION_TIMEOUT_WAIT + RECOVERY_WINDOW:.0f} s without tester present ...")
    tester.pump(SESSION_TIMEOUT_WAIT)
    after, _ = tester.measure(RECOVERY_WINDOW)
    result["back_after_session_timeout"] = not missing(after)
    print(f"messages back after the session timed out: {'yes' if result['back_after_session_timeout'] else 'no'}")

  if programming:
    # the radar is reported to fault when asked for the default session, only do it if it stays silent
    if result.get("back_after_session_timeout", True):
      return
  else:
    step("enable communication", tester.request(ENABLE_REQUEST))
  step("default session", tester.request(DEFAULT_SESSION))

  if stopped:
    tester.pump(SETTLE_TIME)
    final, _ = tester.measure(RECOVERY_WINDOW)
    result["still_missing"] = missing(final)
    if result["still_missing"]:
      print(f"STILL MISSING: {', '.join(result['still_missing'])}. Cycle the ignition.")
    else:
      print("all messages are back")


def run(tester: Tester, args, names: dict[int, str]) -> dict:
  result: dict = {"addr": hex(args.addr), "bus": args.bus, "method": args.method, "steps": []}

  def step(name: str, resp: bytes | None) -> bool:
    print(f"{name}: {describe(resp)}")
    result["steps"].append({"request": name, "response": resp.hex() if resp is not None else None})
    return positive(resp)

  print(f"measuring the bus for {args.baseline:.0f} s ...")
  baseline, _ = tester.measure(args.baseline)
  result["baseline"] = {hex(a): round(r, 2) for a, r in baseline.items()}
  if baseline.get(CRZ_INFO, 0.) < MIN_RATE:
    print(f"no CRZ_INFO on bus {args.bus} ({len(baseline)} IDs seen). Is the ignition on?")
    result["outcome"] = "no CRZ_INFO"
    return result

  # the radar must only be silenced at a standstill with the stock cruise not engaged
  speed = int.from_bytes(tester.last.get(ENGINE_DATA, b"\xff" * 8)[2:4], "big") * 0.01  # kph
  cruise_active = bool(tester.last.get(CRZ_CTRL, b"\xff")[0] & 0x8)
  result.update(speed_kph=round(speed, 2), cruise_active=cruise_active)
  if speed > 0. or cruise_active:
    print(f"not safe to start: speed {speed:.1f} kph, cruise {'active' if cruise_active else 'not active'}")
    result["outcome"] = "car moving or cruise active"
    return result

  if not step("tester present", tester.request(TESTER_PRESENT)):
    result["outcome"] = "radar does not answer"
    return result

  programming = args.method == "programming"
  if not programming and not step("extended session", tester.request(EXTENDED_SESSION)):
    result["outcome"] = "extended session refused"
    return result

  disabled_by = None
  try:
    for name, req in [("programming session", PROGRAMMING_SESSION)] if programming else DISABLE_REQUESTS:
      if step(name, tester.request(req)):
        disabled_by = result["disabled_by"] = name
        break
    if disabled_by is None:
      result["outcome"] = f"{'programming session' if programming else 'communication control'} refused"
      return result

    tester.pump(SETTLE_TIME)
    print(f"holding the session for {args.hold:.0f} s, watch the instrument cluster ...")
    held, presents = tester.measure(args.hold, keep_session=True, quiet=programming)
    result["held"] = {hex(a): round(r, 2) for a, r in held.items()}
    result["tester_present_while_held"] = dict(Counter(presents))

    judged = {a for a, r in baseline.items() if r >= MIN_RATE}
    stopped = {a for a in judged if held.get(a, 0.) < STOPPED_RATIO * baseline[a]}
    changed = {a for a in judged - stopped if baseline[a] >= MIN_CHANGED_RATE and abs(held.get(a, 0.) - baseline[a]) > 0.2 * baseline[a]}
    appeared = {a for a, r in held.items() if r >= MIN_RATE and a not in baseline}
    result.update(stopped=[hex(a) for a in sorted(stopped)],
                  changed=[hex(a) for a in sorted(changed)], appeared=[hex(a) for a in sorted(appeared)])

    columns = [("before", baseline), ("silenced", held)]
    print_rates("stopped", stopped, names, columns)
    print_rates("rate changed by more than 20 %", changed, names, columns)
    print_rates("new", appeared, names, columns)
    if presents:
      print(f"\ntester present while silenced: {dict(Counter(presents))}")
  finally:
    release(tester, result, baseline, step, programming)

  result["outcome"] = "radar silenced" if CRZ_INFO in stopped else "request accepted, CRZ_INFO kept running"
  return result


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--addr", type=lambda x: int(x, 0), default=0x764, help="radar diagnostic address (default: 0x764)")
  parser.add_argument("--bus", type=int, default=0)
  parser.add_argument("--method", choices=("programming", "comm-control"), default="programming",
                      help="programming: hold the programming session. comm-control: UDS service 0x28")
  parser.add_argument("--baseline", type=float, default=10., help="seconds to measure before the test")
  parser.add_argument("--hold", type=float, default=30., help="seconds to keep the radar silent")
  parser.add_argument("--out", help="result file (default: /data/media/0/radar_disable_<time>.json)")
  args = parser.parse_args()

  try:
    check_output(["pidof", "pandad"])
    print("pandad is running, stop openpilot first: tmux kill-session -t comma")
    sys.exit(1)
  except CalledProcessError as e:
    if e.returncode != 1:  # 1: no such process
      raise

  from opendbc.car.structs import CarParams
  from panda import Panda

  panda = Panda()
  panda.set_power_save(False)
  # ELM327 only lets diagnostic frames out, param 1 keeps bus 1 off the OBD port
  panda.set_safety_mode(CarParams.SafetyModel.elm327, 1)
  panda.can_clear(0xFFFF)

  tester = Tester(panda, args.bus, args.addr)
  try:
    result = run(tester, args, message_names())
  finally:
    panda.set_safety_mode(CarParams.SafetyModel.noOutput)

  print(f"\noutcome: {result['outcome']}")
  # not /data/tmp, which is wiped on every boot
  out = args.out or f"/data/media/0/radar_disable_{time.strftime('%Y%m%d_%H%M%S')}.json"
  try:
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w") as f:
      json.dump(result, f, indent=1)
    print(f"saved to {out}")
  except OSError as e:
    print(f"could not save the result: {e}")


if __name__ == "__main__":
  main()
