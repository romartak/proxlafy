#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Proxlafy · Proxmark3 (Iceman) client wrapper · envoltorio del cliente Proxmark3 (Iceman)

Keeps ONE persistent `pm3` client session alive (over a pseudo-terminal, with pexpect) so commands are
fast. All device access goes through this class, serialized by a lock. A demo mode lets the panel and the
UI run with no hardware. Card knowledge lives in catalog.py.

Persistent emulation · Emulación persistente:
  start_sim() writes the chosen card to a state file and begins emulating. If the Proxmark (or the whole
  kit) loses power, the intent survives: on the next boot a monitor calls resume_if_needed() and the kit
  starts emulating that same card again as soon as the device is back — until you cancel it in the panel.

Commands assume the Iceman firmware. On official firmware some syntaxes differ (PM3_FIRMWARE="official").
"""

import os
import re
import sys
import glob
import json
import time
import threading

try:
    import pexpect  # type: ignore
except Exception:  # pragma: no cover
    pexpect = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import catalog  # noqa: E402
import feasibility  # noqa: E402
import standalone as standalone_mod  # noqa: E402
import extras  # noqa: E402

PROMPT = re.compile(r"pm3 -->\s*$")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Honest outcome detection for write/clone/wipe. We read the Proxmark's own words instead of
# guessing: explicit failure markers lose, explicit success markers win, anything else is
# "unclear" so the caller re-reads the card to decide.
_ERR_RE = re.compile(
    r"(?:^|\s)(?:\[-\]|\[!\])|"
    r"\b(error|fail(?:ed|ure)?|unknown\s+command|invalid|usage:|not\s+found|"
    r"no\s+(?:tag|card|known|answer|response)|can'?t|cannot|couldn'?t|timeout|timed\s+out|"
    r"aborted|denied|missing|no\s+such\s+file|please\s+run|wrong\s+key|auth(?:entication)?\s+fail)\b",
    re.I)
_OK_RE = {
    "clone": re.compile(r"\b(done|written|wrote|cloned|clon(?:e|ing)\s+ok|success(?:fully)?|verified|verify\s+ok)\b", re.I),
    "wipe": re.compile(r"\b(done|wiped|cleared|erased|success(?:fully)?|written|wrote|blank)\b", re.I),
}
# A clone/wipe is only called FAILED on an unambiguous failure phrase — NOT on the noisy `[-]` markers
# the client prints for ordinary sub-steps. This stops good clones from being reported as failures.
_HARD_FAIL_RE = re.compile(
    r"\b(error|fail(?:ed|ure)?|no\s+(?:tag|card|known|answer|response)\b|not\s+found|"
    r"unknown\s+command|usage:|can'?t\b|cannot|timeout|timed\s+out|aborted|denied|"
    r"wrong\s+key|auth(?:entication)?\s+fail|no\s+such\s+file)\b", re.I)
# Dump file the Proxmark saved during a decode/dump — captured so a later clone can write it back.
_DUMP_FILE_RE = re.compile(r"((?:hf|lf)[-\w]*?-dump\.(?:bin|eml|json)|\S+-dump\.(?:bin|eml|json))", re.I)
_SAVED_RE = re.compile(r"[Ss]aved?.*?\bto\b.*?(\S+\.(?:bin|eml|json))")


def _clean(text):
    return ANSI.sub("", text or "").replace("\r", "")


def _first_err_line(out):
    for ln in (out or "").splitlines():
        if _ERR_RE.search(ln):
            return ln.strip()[:200]
    return ((out or "").strip().splitlines() or [""])[-1][:200]


def _first_hard_line(out):
    """First line with an unambiguous failure phrase (for clone/wipe verdicts)."""
    for ln in (out or "").splitlines():
        if _HARD_FAIL_RE.search(ln):
            return ln.strip()[:200]
    return ((out or "").strip().splitlines() or [""])[-1][:200]


def _judge(out, kind):
    """Return (ok, reason). ok is True/False/None (None = unclear → informational only).

    For clone/wipe a FAILURE is declared only on an unambiguous failure phrase
    (``_HARD_FAIL_RE``), never on the noisy ``[-]``/``[!]`` markers the client
    prints for ordinary sub-steps. This stops good clones from being reported as
    failures. A success phrase wins over a hard-fail phrase (pm3 often prints a
    benign "no known card" line and *then* "done")."""
    text = out or ""
    ok = _OK_RE[kind].search(text)
    if kind in ("clone", "wipe"):
        if ok:
            return True, ""
        if _HARD_FAIL_RE.search(text):
            return False, _first_hard_line(text)
        return None, ""
    err = _ERR_RE.search(text)
    if ok and not err:
        return True, ""
    if err and not ok:
        return False, _first_err_line(text)
    if ok and err:
        # both appear: trust the failure marker, but keep it unclear so a re-read can overrule.
        return None, _first_err_line(text)
    return None, ""


def _find_dump_file(out):
    m = _SAVED_RE.search(out or "") or _DUMP_FILE_RE.search(out or "")
    return m.group(1) if m else None


def _norm(v):
    """Normalize an identifier (strip spaces, upper-case) so re-read comparisons are robust."""
    return re.sub(r"\s+", "", str(v)).upper() if v else ""


def _label(entry, fields):
    if not entry:
        return ""
    f = fields
    if entry["key"] == "hid_prox" and f.get("fc"):
        return "FC %s · CN %s" % (f.get("fc"), f.get("cn"))
    for k in ("id", "uid", "csn", "idm", "raw"):
        if f.get(k):
            return f[k]
    if f.get("fc") and f.get("cn"):
        return "FC %s · CN %s" % (f["fc"], f["cn"])
    return entry["name"]


class PM3:
    def __init__(self, client="pm3", port="auto", firmware="iceman", demo=False, state_dir=None):
        self.client = client or "pm3"
        self.port = port or "auto"
        self.firmware = firmware or "iceman"
        self.demo = bool(demo) or os.environ.get("PROXLAFY_DEMO") == "1"
        self.state_dir = state_dir or "/var/lib/proxlafy"
        self._lock = threading.RLock()
        self._child = None
        self._online = False
        self._connected = bool(self.demo)   # cached device presence (updated in the background)
        self._active = None       # card we INTEND to emulate (persisted) · tarjeta que se quiere emular
        self._sim_running = False  # whether the sim command is actually running now
        self._repeat = True        # keep re-emitting (burst sims) so it emits many times · reemitir en bucle
        self._pulses = 0           # how many times the sim has been (re)fired this session · pulsos emitidos
        self._sim_err = ""         # last emit-specific error (surfaced to the panel) · último error de emisión
        self._stop_emit = threading.Event()
        self._emit_thread = None
        self._emit_probe = 3.0     # s: how long we wait to tell a live (blocking) sim from a finished burst
        self._emit_gap = 0.05      # s: tiny gap between repeated bursts (emit again and again)
        self._version = "Iceman (demo)" if self.demo else "?"
        self._last_err = ""
        self._demo_i = 0
        self._demo_standalone = None   # demo: pretend a mode is flashed
        self._flashing = False
        self._load_active()

    # ================================================================ session
    def _find_port(self):
        """Resolve the Proxmark serial port. Returns None when no device is plugged in,
        so we never launch the `pm3` auto-detect (which can hang scanning Bluetooth)."""
        if self.port and self.port != "auto":
            return self.port
        for pat in ("/dev/pm3-*", "/dev/ttyACM*", "/dev/ttyUSB*"):
            hits = sorted(glob.glob(pat))
            if hits:
                return hits[0]
        return None

    def _spawn(self):
        if self.demo:
            self._online = True
            return True
        if pexpect is None:
            self._last_err = "pexpect no instalado · pexpect not installed"
            return False
        if self._child is not None and self._child.isalive():
            return True
        port = self._find_port()
        if not port:
            # No device connected: fail fast instead of launching pm3's auto-detect
            # (which scans Bluetooth and hangs), keeping the panel responsive.
            self._online = False
            self._last_err = "sin Proxmark conectado · no Proxmark connected"
            return False
        args = ["-p", port]
        try:
            self._child = pexpect.spawn(self.client, args, encoding="utf-8", codec_errors="replace",
                                        timeout=30, echo=False, dimensions=(60, 220))
            self._child.expect(PROMPT, timeout=30)
            banner = _clean(self._child.before)
            self._online = "offline" not in banner.lower()
            self._version = self._parse_version(banner) or self._version
            return True
        except Exception as e:  # noqa: BLE001
            self._last_err = str(e)
            self._child = None
            self._online = False
            return False

    @staticmethod
    def _parse_version(text):
        m = re.search(r"Iceman[^\n]*", text or "")
        if m:
            return m.group(0).strip()
        m = re.search(r"os:\s*([^\n]+)", text or "")
        return m.group(1).strip() if m else None

    def _device_ready(self):
        if self.demo:
            return True
        if not self._spawn() or self._child is None:
            return False
        # Reaching the `pm3 -->` prompt over `-p <port>` already means a Proxmark answered.
        # Confirm it still talks by running `hw status`: if the command returns to the prompt
        # (no timeout), the device is connected — regardless of the exact wording, which varies
        # between hardware (RDV4, Easy/generic…) and firmware versions.
        try:
            self._raw("hw status", timeout=10)
            return True
        except Exception:  # noqa: BLE001
            return False

    def close(self):
        with self._lock:
            if self._child is not None:
                try:
                    self._child.sendline("quit")
                    self._child.close(force=True)
                except Exception:  # noqa: BLE001
                    pass
                self._child = None

    # ================================================================ raw command
    def _raw(self, command, timeout=25):
        if self.demo:
            return self._demo_run(command)
        if not self._spawn() or self._child is None:
            raise RuntimeError(self._last_err or "cliente no disponible · client unavailable")
        try:
            self._child.sendline(command)
            self._child.expect(PROMPT, timeout=timeout)
            return _clean(self._child.before)
        except pexpect.TIMEOUT:
            try:
                self._child.sendintr(); self._child.expect(PROMPT, timeout=5)
            except Exception:  # noqa: BLE001
                self.close()
            raise RuntimeError("tiempo agotado · timed out: %s" % command)
        except Exception as e:  # noqa: BLE001
            self.close()
            raise RuntimeError(str(e))

    def run(self, command, timeout=25):
        # Fast refuse (before taking the lock) so a read/console never blocks behind the
        # emitter thread while a card is being emulated.
        if self._sim_running:
            raise RuntimeError("busy: emulando · emulating")
        with self._lock:
            if self._sim_running:
                raise RuntimeError("busy: emulando · emulating")
            return self._raw(command, timeout)

    # ================================================================ status
    def status(self):
        # Non-blocking: returns the device state CACHED by the background monitor, so the panel
        # (login, first paint, every poll) answers instantly instead of waiting on `hw status`.
        connected = True if (self._sim_running or self.demo) else self._connected
        return {
            "connected": connected, "online": self._online or self.demo,
            "firmware": self._version, "demo": self.demo,
            "simulating": self._active if self._sim_running else None,
            "pending_sim": self._active if (self._active and not self._sim_running) else None,
            "repeat": self._repeat, "pulses": self._pulses, "sim_error": self._sim_err,
            "error": self._last_err,
        }

    def refresh_device(self):
        """Background device probe (runs `hw status`). Called by the server monitor, OFF the request path."""
        if self.demo:
            self._connected = True
            return
        try:
            with self._lock:
                self._connected = True if self._sim_running else self._device_ready()
        except Exception:  # noqa: BLE001
            self._connected = False

    # ================================================================ read / classify
    def read(self, band="auto"):
        outputs = []
        if band in ("auto", "lf"):
            out = self.run("lf search", timeout=40)
            outputs.append(("lf", out))
            card = self._classify("lf", out)
            if card:
                return card
        if band in ("auto", "hf"):
            out = self.run("hf search", timeout=40)
            outputs.append(("hf", out))
            card = self._classify("hf", out)
            if card:
                return card
        return None

    def _classify(self, band, out):
        entry, fields = catalog.classify(out, band)
        if not entry:
            return None
        caps = catalog.capabilities(entry, fields)
        card = {
            "band": band, "type": entry["name"], "key": entry["key"],
            "label": _label(entry, fields), "data": fields, "caps": caps,
            "raw_output": (out or "")[-4000:],
        }
        return feasibility.enrich(card)

    # ================================================================ decode / deep read
    def decode(self, card):
        """Run the card's decode step (key recovery / dump) and enrich the card. Returns (card, result)."""
        key = (card.get("caps") or {}).get("decode") or card.get("key")
        op = (card.get("caps") or {}).get("decode")
        if not op:
            return card, {"ok": True, "message": "nada que decodificar · nothing to decode"}
        out = ""
        try:
            if op == "mf_autopwn":
                out = self.run("hf mf autopwn", timeout=600)
                keys = re.findall(r"([0-9A-Fa-f]{12})", out)
                card.setdefault("data", {})["keys_found"] = len(set(keys))
                card["data"]["dump"] = True
                card["decoded"] = True
                self._remember_dump(card, out)
            elif op in ("iclass_dump", "mfu_dump", "iso15_dump", "topaz_dump", "t55xx_dump", "em4x05_dump"):
                cmd = {
                    "iclass_dump": "hf iclass dump", "mfu_dump": "hf mfu dump",
                    "iso15_dump": "hf 15 dump", "topaz_dump": "hf topaz dump",
                    "t55xx_dump": "lf t55xx dump", "em4x05_dump": "lf em 4x05 dump",
                }[op]
                out = self.run(cmd, timeout=120)
                card.setdefault("data", {})["dump"] = True
                card["decoded"] = True
                self._remember_dump(card, out)
            else:  # info/enum ops (desfire, felica, legic, plus, 14b)
                cmd = {
                    "mfdes_enum": "hf mfdes enum", "felica_info": "hf felica info",
                    "legic_info": "hf legic info", "mfp_info": "hf mf info", "iso14b_info": "hf 14b info",
                }.get(op, "hw status")
                out = self.run(cmd, timeout=60)
                card["decoded"] = True
            feasibility.enrich(card)
            return card, {"ok": True, "output": out[-2000:]}
        except Exception as e:  # noqa: BLE001
            return card, {"ok": False, "error": str(e), "output": out[-2000:]}

    # ================================================================ emulate (persistent)
    def build_sim(self, card):
        entry = catalog.CATALOG_BY_KEY.get(card.get("key"))
        if not entry:
            return None
        return catalog.build_cmd("sim", entry, card.get("data", {}))

    # HF cards clone by writing their dumped memory back to a magic/writable blank — which means a
    # dump file must exist first (produced by Decode/Dump). We build those commands here so we can
    # inject the captured file and give a clear "dump first" message when it is missing.
    _HF_CLONE = {
        "mifare_classic": 'hf mf cload -f "%s"',      # gen1a magic (chinese) load
        "mifare_ultralight": 'hf mfu restore -f "%s"',
        "iclass": 'hf iclass restore -f "%s"',
    }
    _NEEDS_DUMP = set(_HF_CLONE)

    def _remember_dump(self, card, out):
        f = _find_dump_file(out)
        if f:
            card.setdefault("data", {})["_dump_file"] = f
            card["data"]["dump_file"] = f

    def build_clone(self, card):
        key = card.get("key")
        if key in self._HF_CLONE:
            dump = (card.get("data") or {}).get("_dump_file")
            if not dump:
                return None   # caller turns this into a clear "run Decode/Dump first" message
            return self._HF_CLONE[key] % dump
        entry = catalog.CATALOG_BY_KEY.get(key)
        if not entry:
            return None
        return catalog.build_cmd("clone", entry, card.get("data", {}))

    def start_sim(self, card, seconds=0, repeat=True):
        """Set the card as the active emulation (persisted) and begin emulating.
        seconds > 0 auto-stops after that long (timed emission).
        repeat=True keeps re-firing the sim so the card is emitted again and again
        (useful for readers that need several presentations) · emitir muchas veces."""
        with self._lock:
            cmd = self.build_sim(card)
            if not cmd:
                raise RuntimeError("tipo no soportado para emular · unsupported for emulation: %s" % card.get("type"))
            self._active = {"id": card.get("id"), "name": card.get("name"), "label": card.get("label"),
                            "type": card.get("type"), "key": card.get("key"), "band": card.get("band"),
                            "data": card.get("data", {})}
            self._repeat = bool(repeat)
            self._pulses = 0
            self._sim_err = ""
            self._save_active(cmd)
        self._begin_emit()
        if seconds and seconds > 0:
            t = threading.Timer(float(seconds), self.stop_sim)
            t.daemon = True
            t.start()
        return cmd

    def _begin_emit(self):
        """Start (or re-start) the emitter so the active card is actually transmitting."""
        if self._active is None:
            return
        if self.demo:
            with self._lock:
                self._sim_running = True
                if not self._pulses:
                    self._pulses = 1
            return
        if self._emit_thread is not None and self._emit_thread.is_alive():
            return
        self._stop_emit.clear()
        self._emit_thread = threading.Thread(target=self._emit_loop, daemon=True)
        self._emit_thread.start()

    def _emit_loop(self):
        """Keep the active card emitting. A single sim command that BLOCKS means the client is
        transmitting on its own, so we just leave it running; one that RETURNS was a finite burst,
        so (when repeat is on) we fire it again and again — that is 'emit many times'."""
        while not self._stop_emit.is_set():
            with self._lock:
                if self._active is None or self._stop_emit.is_set():
                    break
                cmd = self._active.get("_cmd") or self.build_sim(self._active)
                if not cmd:
                    self._sim_err = "sim no soportada · unsupported"
                    self._sim_running = False
                    break
                state = self._emit_pulse(cmd)
            if state == "error":
                with self._lock:
                    self._sim_running = False
                break
            if state == "live":
                # The client is transmitting continuously; nothing more to do until we stop.
                with self._lock:
                    self._sim_running = True
                break
            if state == "nodev":
                # Device not ready (e.g. just after a power cycle); wait briefly and retry.
                if self._stop_emit.wait(2.0):
                    break
                continue
            # state == "burst": a finite transmission just completed.
            with self._lock:
                self._sim_running = True
            if not self._repeat:
                break
            if self._stop_emit.wait(self._emit_gap):   # tiny gap, then emit again
                break

    def _emit_pulse(self, cmd):
        """Fire the sim once. Returns 'live' (still blocking = transmitting), 'burst' (returned
        cleanly), 'error' (the command failed), or 'nodev' (no device). Caller holds the lock."""
        if not self._spawn() or self._child is None:
            return "nodev"
        try:
            self._child.sendline(cmd)
        except Exception:  # noqa: BLE001
            self.close()
            self._sim_err = self._last_err or "envío falló · send failed"
            return "error"
        try:
            self._child.expect(PROMPT, timeout=self._emit_probe)
        except pexpect.TIMEOUT:
            self._pulses += 1
            self._sim_err = ""
            return "live"   # still running = emitting continuously
        except Exception:  # noqa: BLE001
            self.close()
            self._sim_err = "cliente perdido · client lost"
            return "error"
        out = _clean(self._child.before)
        if re.search(r"\b(error|fail(?:ed)?|unknown|invalid|usage|not\s+found|no\s+such)\b", out, re.I):
            last = [l for l in out.splitlines() if l.strip()]
            self._sim_err = (last[-1].strip()[:200] if last else "sim falló · sim failed")
            return "error"
        self._pulses += 1
        self._sim_err = ""
        return "burst"

    def _ensure_sim(self, cmd=None):
        """Back-compat shim: make sure the active card is emitting (used by older callers/tests)."""
        if self._active is None or self._sim_running:
            return
        self._begin_emit()

    def resume_if_needed(self):
        """Called periodically by the server monitor. Re-starts a persisted emulation after a power cycle."""
        with self._lock:
            if self._active is None:
                return
            if self.demo:
                self._sim_running = True
                if not self._pulses:
                    self._pulses = 1
                return
            alive = self._emit_thread is not None and self._emit_thread.is_alive()
            if self._sim_running and (self._child is None or not self._child.isalive()):
                self._sim_running = False   # the device went away; the sim is not really running
            need = (not alive) and (not self._sim_running)
        if need:
            self._begin_emit()

    def stop_sim(self):
        self._stop_emit.set()
        t = self._emit_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=6)
        with self._lock:
            was = self._active is not None
            self._active = None
            self._clear_active()
            if self._sim_running and not self.demo and self._child is not None:
                try:
                    self._child.sendintr(); self._child.sendline(""); self._child.expect(PROMPT, timeout=8)
                except Exception:  # noqa: BLE001
                    self.close()
            self._sim_running = False
            self._pulses = 0
            self._sim_err = ""
            return was

    def active(self):
        return self._active

    # ================================================================ write / clone to blank
    _CLONE_ATTEMPTS = 3   # a single T5577 write often doesn't "take"; retry until the card confirms it

    def write_card(self, card, verify=True, attempts=None):
        """Clone a card onto a physical blank and CONFIRM it landed by reading the blank back.

        A single write to a T5577/EM4305 frequently does not stick (coupling, config block),
        which is why a wiped card reads back empty. So we write, re-read the BLANK, and if the
        identity isn't on it yet we retry the write (up to ``attempts``). Returns a verdict plus
        a per-attempt log so the panel can show exactly what happened on each try."""
        key = card.get("key")
        # HF clones need the card's memory dumped to a file first.
        if key in self._NEEDS_DUMP and not (card.get("data") or {}).get("_dump_file"):
            raise RuntimeError(
                "Falta el volcado · dump needed: primero pulsa «Recuperar claves y volcar» "
                "(Decodificar) sobre esta tarjeta, luego clónala. · run Decode/Dump first, then clone.")
        cmd = self.build_clone(card)
        if not cmd:
            raise RuntimeError("escritura no soportada para · write unsupported for: %s" % card.get("type"))
        secure = bool(catalog.CATALOG_BY_KEY.get(key, {}).get("secure"))
        tries = max(1, int(attempts if attempts is not None else self._CLONE_ATTEMPTS)) if verify else 1

        if self.demo:
            d = card.get("data", {})
            compare = [{"field": k, "orig": d[k], "read": d[k], "match": True}
                       for k in ("raw", "id", "uid", "csn", "idm", "fc", "cn") if d.get(k)]
            result = {"ok": True, "command": cmd, "output": "demo: escrito y confirmado · written & confirmed",
                      "reason": "", "verified": True, "verify_label": card.get("label"),
                      "verify_scope": "identity" if secure else "full", "compare": compare,
                      "attempts_made": 1,
                      "steps": [{"attempt": 1, "command": cmd, "judge": "ok",
                                 "detected": True, "read_label": card.get("label"), "verified": True}]}
            if secure:
                self._add_secure_note(result)
            return result

        # A running emulation would make the write a no-op (device busy) — stop it first.
        if self._sim_running:
            try:
                self.stop_sim()
            except Exception:  # noqa: BLE001
                pass

        steps = []
        last_out = ""
        compare, verified, vlabel, scope = [], None, None, ("identity" if secure else "full")
        for i in range(1, tries + 1):
            out = self.run(cmd, timeout=90)
            last_out = out
            ok, reason = _judge(out, "clone")
            step = {"attempt": i, "command": cmd,
                    "judge": ("fail" if ok is False else ("ok" if ok else "unclear")),
                    "reason": reason}
            if ok is False:
                # Unambiguous write error from the client — stop, report the failure honestly.
                step["detected"] = None
                steps.append(step)
                result = {"ok": False, "command": cmd, "output": out[-2000:], "reason": reason,
                          "compare": [], "verified": None, "verify_scope": scope,
                          "verify_label": None, "attempts_made": i, "steps": steps}
                return result
            if not verify:
                steps.append(step)
                return {"ok": True, "command": cmd, "output": out[-2000:], "reason": reason,
                        "compare": [], "verified": None, "verify_scope": "none",
                        "verify_label": None, "attempts_made": i, "steps": steps}
            # Read the BLANK back and see whether the identity is actually on it now.
            compare, verified, vlabel, scope = self._compare_readback(card)
            step["detected"] = vlabel is not None
            step["read_label"] = vlabel
            step["verified"] = verified
            steps.append(step)
            if verified:
                break
            # Not confirmed (blank or mismatch): settle briefly and retry the write.
            if i < tries:
                try:
                    time.sleep(0.4)
                except Exception:  # noqa: BLE001
                    pass

        result = {"ok": True, "command": cmd, "output": last_out[-2000:], "reason": "",
                  "compare": compare, "verified": verified, "verify_label": vlabel,
                  "verify_scope": scope, "attempts_made": len(steps), "steps": steps}
        if secure and verified:
            self._add_secure_note(result)
        if verified is False:
            result["note_es"] = ("Tras %d intento(s) de escritura, al releer la tarjeta los datos NO coinciden. "
                                 "El blanco puede no ser del tipo correcto (p. ej. no es T5577), estar protegido "
                                 "con contraseña, o estar mal colocado. Límpialo y vuelve a intentarlo." % len(steps))
            result["note_en"] = ("After %d write attempt(s), the re-read data does NOT match. The blank may be the "
                                 "wrong type (e.g. not a T5577), password-protected, or badly positioned. "
                                 "Wipe it and try again." % len(steps))
        elif verified is None:
            result["note_es"] = ("Tras %d intento(s), la tarjeta sigue leyéndose VACÍA. No se detecta nada en el "
                                 "blanco. Recoloca la tarjeta en el centro de la antena, comprueba que es un T5577/"
                                 "EM4305 regrabable, límpiala y reintenta." % len(steps))
            result["note_en"] = ("After %d attempt(s), the card still reads EMPTY — nothing detected on the blank. "
                                 "Recenter it on the antenna, confirm it's a rewritable T5577/EM4305, wipe and "
                                 "retry." % len(steps))
        return result

    def _add_secure_note(self, result):
        result["note_es"] = ("Se verificó la identidad (UID), no los sectores. En tarjetas cifradas la copia "
                             "solo sirve si el volcado tenía TODAS las claves — pruébala en el lector.")
        result["note_en"] = ("Identity (UID) verified, not the sectors. On encrypted cards the clone only "
                             "works if the dump had ALL keys — test it on the real reader.")

    def _compare_readback(self, card):
        """Re-read the just-written card and return (compare, verified, label, scope).

        ``compare`` is a list of {field, orig, read, match} rows — information only.
        ``verified`` is True (a strong identifier matched), False (strong fields read but
        none matched) or None (nothing readable → couldn't confirm). This NEVER fails a clone;
        it only tells the user whether the data looks equal."""
        try:
            check = self.read(card.get("band", "auto"))
        except Exception:  # noqa: BLE001
            return [], None, None, "identity"
        orig = card.get("data", {}) or {}
        chk = (check or {}).get("data", {}) or {}
        secure = bool(catalog.CATALOG_BY_KEY.get(card.get("key"), {}).get("secure"))
        strong = [k for k in ("raw", "id", "uid", "csn", "idm") if orig.get(k)]
        show = strong + [k for k in ("fc", "cn") if orig.get(k)]
        compare = []
        for k in show:
            o, r = orig.get(k), chk.get(k)
            compare.append({"field": k, "orig": o, "read": r,
                            "match": bool(o and r and _norm(o) == _norm(r))})
        if not check:
            return compare, None, None, ("identity" if secure else ("full" if strong else "label"))
        if strong:
            verified = any(_norm(orig[k]) == _norm(chk.get(k)) for k in strong)
            scope = "identity" if secure else "full"
        else:
            verified = bool(check.get("label")) and check.get("label") == card.get("label")
            scope = "label"
        return compare, bool(verified), check.get("label"), scope

    # ================================================================ wipe a physical blank
    _WIPE = {
        "t5577": "lf t55xx wipe",
        "em4305": "lf em 4x05 wipe",
        "mifare": "hf mf cwipe",          # gen1a magic (chinese) wipe — NOT `hf mf wipe` (that needs keys)
    }
    _WIPE_LABEL = {
        "t5577": "T5577 (LF blank · blanco LF)",
        "em4305": "EM4305 (LF blank · blanco LF)",
        "mifare": "magic MIFARE gen1a (HF blank · blanco HF)",
    }

    def wipe(self, kind="t5577"):
        """Erase a rewritable/magic card back to blank so a library card can be written onto it."""
        cmd = self._WIPE.get(kind)
        if not cmd:
            raise RuntimeError("tipo de blanco no soportado · unsupported blank: %s" % kind)
        if self.demo:
            return {"ok": True, "kind": kind, "command": cmd, "reason": "",
                    "output": "demo: tarjeta limpiada · card wiped"}
        out = self.run(cmd, timeout=90)
        ok, reason = _judge(out, "wipe")
        if ok is None:
            # No clear word either way: treat a clean return (no error markers) as success.
            ok = not _ERR_RE.search(out or "")
            if not ok and not reason:
                reason = _first_err_line(out)
        return {"ok": bool(ok), "kind": kind, "command": cmd, "reason": reason, "output": out[-2000:]}

    @classmethod
    def wipe_kinds(cls):
        return [{"kind": k, "label": cls._WIPE_LABEL[k], "command": cls._WIPE[k]} for k in cls._WIPE]

    def _default_blank(self, card):
        """Pick the blank-wipe kind that matches a card's band (LF→t5577, HF→mifare)."""
        return "t5577" if card.get("band") == "lf" else "mifare"

    def clone_workflow(self, card, wipe_first=False, blank=None, attempts=None):
        """Guided end-to-end clone: (optionally) wipe the blank, then clone WITH read-back
        confirmation and retries. Returns a single result carrying both stages so the panel can
        show the whole flow and a final verdict."""
        flow = []
        if wipe_first:
            kind = blank or self._default_blank(card)
            try:
                wres = self.wipe(kind)
            except Exception as e:  # noqa: BLE001
                wres = {"ok": False, "kind": kind, "reason": str(e), "command": self._WIPE.get(kind, "")}
            flow.append({"stage": "wipe", "ok": bool(wres.get("ok")), "kind": kind,
                         "command": wres.get("command"), "reason": wres.get("reason")})
            if not wres.get("ok"):
                return {"ok": False, "command": wres.get("command"), "reason": wres.get("reason")
                        or "no se pudo limpiar el blanco · couldn't wipe the blank",
                        "compare": [], "verified": None, "verify_scope": "none",
                        "verify_label": None, "attempts_made": 0, "steps": [], "flow": flow,
                        "stage_failed": "wipe"}
        res = self.write_card(card, verify=True, attempts=attempts)
        flow.append({"stage": "clone", "ok": bool(res.get("ok")),
                     "verified": res.get("verified"), "attempts": res.get("attempts_made")})
        res["flow"] = flow
        return res

    # ================================================================ device / antenna
    def device_status(self):
        """Antenna health (LF/HF voltages) from `hw tune`, plus connection + standalone."""
        base = {"standalone": self.standalone_status().get("current")}
        if self.demo:
            base.update({"lf_v": 32.4, "hf_v": 8.1, "lf_ok": True, "hf_ok": True, "demo": True})
            return base
        try:
            out = self.run("hw tune", timeout=20)
            base.update(extras.parse_tune(out))
        except Exception as e:  # noqa: BLE001
            base["error"] = str(e)
        return base

    # ================================================================ standalone modes
    def standalone_status(self):
        """Which standalone mode the firmware currently reports (or None)."""
        if self.demo:
            return {"ok": True, "current": self._demo_standalone, "flashing": self._flashing}
        try:
            out = self.run("hw status", timeout=10)
            return {"ok": True, "current": standalone_mod.parse_current(out), "flashing": self._flashing}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "current": None, "flashing": self._flashing, "error": str(e)}

    def program_standalone(self, mode, log=None):
        """Build + flash a standalone mode. Long and irreversible-ish; the server runs it in a thread.
        `log` is an optional callable(line) for live progress."""
        log = log or (lambda *_a: None)
        if mode not in standalone_mod.MODES_BY_ID:
            return {"ok": False, "error": "modo desconocido · unknown mode: %s" % mode}
        if self._flashing:
            return {"ok": False, "error": "ya se está grabando · already flashing"}
        self._flashing = True
        try:
            if self.demo:
                for step in ("Seleccionando modo en Makefile.platform",
                             "make clean && make -j (compilando firmware)…",
                             "Grabando imagen (no desconectes)…",
                             "✔ Listo (demo): modo %s grabado" % mode):
                    log(step)
                    time.sleep(0.4)
                self._demo_standalone = mode
                return {"ok": True, "mode": mode}
            # live: run the helper script and stream its output
            import subprocess
            here = os.path.dirname(os.path.abspath(__file__))
            script = os.path.join(here, "proxlafy-standalone.sh")
            proc = subprocess.Popen(["bash", script, mode], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
            for line in iter(proc.stdout.readline, ""):
                line = line.rstrip("\n")
                if line:
                    log(line)
            proc.wait()
            return {"ok": proc.returncode == 0, "mode": mode, "rc": proc.returncode}
        finally:
            self._flashing = False

    # ================================================================ persistence
    @property
    def _active_path(self):
        return os.path.join(self.state_dir, "active_sim.json")

    def _save_active(self, cmd):
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            data = dict(self._active); data["_cmd"] = cmd; data["started"] = time.time()
            with open(self._active_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except OSError:
            pass

    def _clear_active(self):
        try:
            os.remove(self._active_path)
        except OSError:
            pass

    def _load_active(self):
        try:
            with open(self._active_path, "r", encoding="utf-8") as f:
                self._active = json.load(f)
        except (OSError, ValueError):
            self._active = None

    # ================================================================ demo backend
    _DEMO_CARDS = [
        "\n[+] Valid HID Prox ID found!\n[+] HID H10301 26-bit; FC: 123 CN: 45678 (raw: 2004d1a35b)\n",
        "\n[+] EM 410x ID 1A2B3C4D5E\n[=]  Format: Unique\n",
        "\n[+] Indala (len 64)  Raw: a0000000c2f3e4b1  FC: 42  Card: 1337\n",
        "\n[+] AWID 26 FC: 200 Card: 31337\n",
        "\n[+] Chipset detection: T55xx\n[=]  block 0: 000880E0\n[=]  (blank / writable)\n",
        "\n[+] EM4x05/4x69\n[=]  word 0: 00008040\n[=]  (writable)\n",
        "\n[+] MIFARE Classic 1K\n[=]  UID: 04 A3 2B 9C\n[=]  ATQA: 00 04  SAK: 08\n",
        "\n[+] MIFARE Ultralight EV1\n[=]  UID: 04 51 7A B2 C1 33 80\n[=]  NTAG 215\n",
        "\n[+] iCLASS / PicoPass\n[=]  CSN: 00 0B 0F FF F7 FF 12 E0\n[=]  Config: 12 FF FF FF 7F 1F FF 3C\n",
        "\n[+] MIFARE DESFire EV2\n[=]  UID: 04 7A 11 92 33 55 80\n",
        "\n[+] ISO15693 / iCODE SLIX\n[=]  UID: E0 04 01 50 12 34 56 78\n",
    ]

    def _demo_run(self, command):
        c = command.strip().lower()
        if c.startswith("hw status"):
            return "Proxmark3 RFID instrument (demo)\n ARM: fw 4.x\n"
        if c.startswith("hw version"):
            return "Iceman (demo) - compiled for proxlafy\n"
        if c == "lf search":
            lf = [x for x in self._DEMO_CARDS if "MIFARE" not in x and "iCLASS" not in x
                  and "DESFire" not in x and "ISO15693" not in x]
            out = lf[self._demo_i % len(lf)]; self._demo_i += 1
            return out
        if c == "hf search":
            hf = [x for x in self._DEMO_CARDS if any(t in x for t in ("MIFARE", "iCLASS", "ISO15693"))]
            out = hf[self._demo_i % len(hf)]; self._demo_i += 1
            return out
        if c == "hf mf autopwn":
            return ("[+] found keys:\n[+] Sector 0 key A ffffffffffff\n[+] Sector 1 key A a0a1a2a3a4a5\n"
                    "[+] all keys found\n[+] dumped 1024 bytes\n"
                    "[+] Saved 1024 bytes to binary file hf-mf-DEMO1234-dump.bin\n"
                    "[+] Saved to json file hf-mf-DEMO1234-dump.json\n")
        if c.endswith(" dump") or " dump " in c:
            band = "hf" if c.startswith("hf") else "lf"
            return ("demo: %s\n[+] dumped\n[+] Saved to binary file %s-DEMO-dump.bin\n"
                    % (command, band))
        if c.startswith("hf mf cload") or c.endswith("restore") or " restore " in c or c.endswith("cwipe") \
           or c.endswith("wipe") or " wipe " in c or "clone" in c:
            return "demo: %s\n[+] Done!\n" % command
        return "demo: %s\n" % command


if __name__ == "__main__":
    pm = PM3(demo=True, state_dir="/tmp/proxlafy-demo")
    print("status:", pm.status())
    for _ in range(3):
        print("read:", (pm.read() or {}).get("type"))
