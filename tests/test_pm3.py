#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the catalog + Proxmark wrapper · pruebas del catálogo y el envoltorio.
Run · Ejecutar:  python3 tests/test_pm3.py
"""
import os
import sys
import shutil

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "files"))
import catalog  # noqa: E402
from pm3 import PM3  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    print(("  ok  " if cond else "FAIL  ") + name)
    if not cond:
        fails += 1


def raises(fn):
    try:
        fn(); return False
    except Exception:
        return True


# ---- catalog ---------------------------------------------------------------
check("catalog has >= 25 types", len(catalog.CATALOG) >= 25)
check("every entry has notes", all(c.get("notes_en") and c.get("notes_es") for c in catalog.CATALOG))

e, f = catalog.classify("[+] HID H10301 26-bit; FC: 123 CN: 45678 (raw: 2004d1a35b)", "lf")
check("classify HID", e and e["key"] == "hid_prox" and f["fc"] == "123")
# With a raw bitstream present, HID clones/sims by raw (bit-exact, format-safe)
check("HID sim cmd (raw)", catalog.build_cmd("sim", e, f) == "lf hid sim -r 2004D1A35B")
check("HID clone cmd (raw)", catalog.build_cmd("clone", e, f) == "lf hid clone -r 2004D1A35B")
# Without raw, it falls back to reconstructing from FC/CN + format
_nf = {"format": "H10301", "fc": "123", "cn": "45678"}
check("HID sim cmd (fc/cn)", catalog.build_cmd("sim", e, _nf) == "lf hid sim -w H10301 --fc 123 --cn 45678")
check("HID clone cmd (fc/cn)", catalog.build_cmd("clone", e, _nf) == "lf hid clone -w H10301 --fc 123 --cn 45678")

e, f = catalog.classify("[+] MIFARE Classic 1K\n[=] UID: 04 A3 2B 9C", "hf")
check("classify MIFARE", e and e["key"] == "mifare_classic")
caps = catalog.capabilities(e, f)
check("MIFARE is secure + needs decode", caps["secure"] and caps["decode"] == "mf_autopwn")

e, f = catalog.classify("[+] MIFARE DESFire EV2\n[=] UID: 04 7A", "hf")
check("DESFire not clonable", catalog.capabilities(e, f)["clonable"] is False)

# ---- wrapper (demo) --------------------------------------------------------
pm = PM3(demo=True, state_dir="/tmp/proxlafy-test-pm3")
shutil.rmtree("/tmp/proxlafy-test-pm3", ignore_errors=True)
pm = PM3(demo=True, state_dir="/tmp/proxlafy-test-pm3")
st = pm.status()
check("demo status connected", st["connected"] and st["demo"])

card = None
for _ in range(9):
    c = pm.read("lf")
    if c and c["key"] == "hid_prox":
        card = c; break
check("read detects HID", card is not None and card["caps"]["emulable"])
card["id"] = "t1"; card["name"] = "Test"

# ---- persistent emulation --------------------------------------------------
pm.start_sim(card)
check("is simulating", pm.status()["simulating"] is not None)
check("active_sim persisted", os.path.exists(os.path.join("/tmp/proxlafy-test-pm3", "active_sim.json")))
check("read blocked while simulating", raises(lambda: pm.read("lf")))

pm2 = PM3(demo=True, state_dir="/tmp/proxlafy-test-pm3")   # simulate power cycle
check("pending after restart", pm2.status()["pending_sim"] is not None)
pm2.resume_if_needed()
check("resumed after power cycle", pm2.status()["simulating"] is not None)
pm2.stop_sim()
check("cleared after cancel", pm2.status()["simulating"] is None)
check("active_sim removed", not os.path.exists(os.path.join("/tmp/proxlafy-test-pm3", "active_sim.json")))

# ---- decode (pm2 is stopped, so the device is free) ------------------------
mf = None
for _ in range(9):
    c = pm2.read("hf")
    if c and c["key"] == "mifare_classic":
        mf = c; break
check("read detects MIFARE", mf is not None)
if mf:
    mf, res = pm2.decode(mf)
    check("decode MIFARE ok", res["ok"] and mf.get("decoded"))

# ---- feasibility -----------------------------------------------------------
import feasibility  # noqa: E402

hid = {"band": "lf", "type": "HID Prox", "key": "hid_prox", "data": {"fc": "1", "cn": "2"},
       "caps": catalog.capabilities(*catalog.classify("HID H10301 26-bit; FC: 1 CN: 2", "lf"))}
feasibility.enrich(hid)
check("HID feasibility high", hid["feasibility"]["emulate"]["verdict"] == "high")
check("HID has modules", len(hid["modules"]) >= 4)

mc = {"band": "hf", "type": "MIFARE Classic", "key": "mifare_classic", "data": {"uid": "04"},
      "caps": catalog.capabilities(*catalog.classify("MIFARE Classic 1K UID: 04", "hf"))}
feasibility.enrich(mc)
check("MIFARE blocked before decode", any(m["status"] == "blocked" for m in mc["modules"]))
mc["decoded"] = True
feasibility.enrich(mc)
check("MIFARE ready after decode", all(m["status"] != "blocked" for m in mc["modules"]))

blank = {"band": "lf", "type": "T55x7", "key": "t55xx", "data": {}, "caps": {"emulable": False, "clonable": False}}
feasibility.enrich(blank)
check("T55xx is a clone candidate", blank["candidate"] and blank["candidate"]["blank"])

# ---- standalone ------------------------------------------------------------
import standalone  # noqa: E402
check("standalone modes >= 10", len(standalone.MODES) >= 10)
check("LF_SAMYRUN present", "LF_SAMYRUN" in standalone.MODES_BY_ID)
check("parse current mode", standalone.parse_current("Standalone mode..... LF_SAMYRUN") == "LF_SAMYRUN")
logs = []
r = pm.program_standalone("HF_MATTYRUN", log=lambda s: logs.append(s))
check("program standalone ok", r["ok"] and pm.standalone_status()["current"] == "HF_MATTYRUN")

# ---- extras: wiegand, device, emit duration, standalone bridge --------------
import extras  # noqa: E402

wc = {"key": "hid_prox", "data": {"format": "H10301", "fc": "123", "cn": "45678"}}
w = extras.wiegand_decode(wc)
check("wiegand 26-bit", w and w["bits"] == 26 and len(w["binary"]) == 26)
check("wiegand parity bits present", "even_parity" in w and "odd_parity" in w)
check("standalone_for HID = SAMYRUN", extras.standalone_for({"key": "hid_prox"})["mode"] == "LF_SAMYRUN")
check("standalone_for DESFire = none", extras.standalone_for({"key": "mifare_desfire"})["mode"] is None)
tune = extras.parse_tune("LF antenna: 32.1 V\nHF antenna: 7.9 V")
check("parse_tune LF/HF", tune["lf_v"] == 32.1 and tune["hf_v"] == 7.9 and tune["lf_ok"] and tune["hf_ok"])

dev = pm.device_status()
check("device_status antenna", dev.get("lf_v") and dev.get("hf_v"))

import time as _t
pm.stop_sim()
pm.start_sim(card, seconds=1)
check("timed emit running", pm.status()["simulating"] is not None)
_t.sleep(1.3)
check("timed emit auto-stopped", pm.status()["simulating"] is None)

wres = pm.write_card(card)
check("write auto-verified", wres.get("verified") is True)
check("write includes data comparison", isinstance(wres.get("compare"), list) and len(wres["compare"]) >= 1)
check("comparison rows have field/orig/read/match", all(
    set(("field", "orig", "read", "match")) <= set(r) for r in wres["compare"]))
# self-verifying clone engine: per-attempt log + attempt count
check("write reports attempts_made", isinstance(wres.get("attempts_made"), int) and wres["attempts_made"] >= 1)
check("write has per-attempt steps", isinstance(wres.get("steps"), list) and len(wres["steps"]) >= 1)
check("step carries attempt/judge/verified", set(("attempt", "judge", "verified")) <= set(wres["steps"][0]))
# combined workflow: wipe then clone, both stages recorded
flow_res = pm.clone_workflow(card, wipe_first=True)
check("workflow ok", flow_res.get("ok") is True)
check("workflow records wipe+clone stages", [s["stage"] for s in flow_res.get("flow", [])] == ["wipe", "clone"])
check("workflow clone verified", flow_res.get("verified") is True)
check("workflow picks LF blank = t5577", pm._default_blank(card) == "t5577")

# ---- repeatable emission (emit many times) ---------------------------------
pm.stop_sim()
pm.start_sim(card, repeat=True)
st = pm.status()
check("emit reports repeat on", st.get("repeat") is True)
check("emit counts pulses", st.get("pulses", 0) >= 1)
check("emit no error", not st.get("sim_error"))
pm.stop_sim()
check("pulses reset after stop", pm.status().get("pulses") == 0)
pm.start_sim(card, repeat=False)
check("emit repeat off honored", pm.status().get("repeat") is False)
pm.stop_sim()

# ---- library: copy / duplicate ---------------------------------------------
import proxlafy_server  # noqa: E402
_libdir = "/tmp/proxlafy-test-lib"
shutil.rmtree(_libdir, ignore_errors=True)
_lib = proxlafy_server.Library(_libdir)
_saved = _lib.save({"type": "HID Prox", "key": "hid_prox", "band": "lf",
                    "label": "FC 1 · CN 2", "name": "Puerta", "data": {"fc": "1", "cn": "2"}})
_dup = _lib.copy(_saved["id"])
check("copy makes a new entry", _dup and _dup["id"] != _saved["id"])
check("copy keeps the data", _dup and _dup.get("data", {}).get("cn") == "2")
check("copy renames", _dup and _dup.get("name", "").startswith("Puerta"))
check("library now has 2", len(_lib.list()) == 2)
check("copy of missing is None", _lib.copy("nope-nope") is None)

# ---- honest outcome detection + wipe/clone hardening -----------------------
import pm3 as _pm3mod  # noqa: E402
check("judge clone success", _pm3mod._judge("[+] Done! wrote block", "clone")[0] is True)
check("judge clone failure", _pm3mod._judge("[-] Error: no card found", "clone")[0] is False)
check("judge clone unclear", _pm3mod._judge("[=] reading...", "clone")[0] is None)
check("judge wipe success", _pm3mod._judge("[+] wiped OK", "wipe")[0] is True)
check("judge failure reason text", bool(_pm3mod._judge("[-] timeout while writing", "clone")[1]))
# noisy `[-]` sub-step markers must NOT be read as a clone failure (source of false "no sirve")
check("judge clone ignores noisy [-] markers",
      _pm3mod._judge("[-] trying key A\n[-] trying key B\n[+] Done! cloned", "clone")[0] is True)
check("judge clone unclear on bare [-] step", _pm3mod._judge("[-] searching for tag", "clone")[0] is None)
check("find dump file json", _pm3mod._find_dump_file("[+] Saved to json file hf-mf-04A32B9C-dump.json") == "hf-mf-04A32B9C-dump.json")
check("find dump file bin", _pm3mod._find_dump_file("saved 1024 bytes to binary file hf-mf-DEAD-dump.bin") == "hf-mf-DEAD-dump.bin")
check("find dump file none", _pm3mod._find_dump_file("nothing here") is None)

# wipe commands: mifare magic uses cwipe (not `hf mf wipe`)
check("mifare wipe uses cwipe", PM3._WIPE["mifare"] == "hf mf cwipe")
check("t5577 wipe cmd", PM3._WIPE["t5577"] == "lf t55xx wipe")

# HF clone needs a dump file first → clear error, not a silent failure
pm3live = PM3(demo=False, state_dir="/tmp/proxlafy-test-live")
mf_card = {"type": "MIFARE Classic", "key": "mifare_classic", "band": "hf", "data": {"uid": "04A32B9C"}}
check("HF clone without dump → None", pm3live.build_clone(mf_card) is None)
check("HF write without dump raises dump-needed", raises(lambda: pm3live.write_card(mf_card)))
mf_card["data"]["_dump_file"] = "hf-mf-04A32B9C-dump.bin"
check("HF clone with dump builds cload -f", "cload" in (pm3live.build_clone(mf_card) or "") and "hf-mf-04A32B9C-dump.bin" in pm3live.build_clone(mf_card))
# LF clone still works straight from the card data (no dump needed); HID prefers raw when present
check("LF HID clone builds (raw-exact)", pm3live.build_clone(card) == "lf hid clone -r 2004D1A35B")

# demo write/wipe report command + reason keys
wd = pm.write_card(card)
check("write result has command", "command" in wd and "reason" in wd)
check("LF write verify scope is full", wd.get("verify_scope") == "full")
ww = pm.wipe("t5577")
check("wipe result has command+reason", "command" in ww and "reason" in ww and ww["ok"])

# secure (encrypted) clone is honest: identity-only verification + a caution note
mf_secure = {"type": "MIFARE Classic", "key": "mifare_classic", "band": "hf",
             "label": "UID 04A32B9C", "data": {"uid": "04A32B9C", "_dump_file": "hf-mf-X-dump.bin"}}
wmf = pm.write_card(mf_secure)
check("secure write verify scope = identity", wmf.get("verify_scope") == "identity")
check("secure write carries caution note", bool(wmf.get("note_es")) and bool(wmf.get("note_en")))

# classification accuracy: positive markers, not mere mentions (HID/iCLASS/MIFARE, AWID/T55x7)
import catalog as _cat
_cases = [
    ("lf", "[+] Valid HID Prox ID found!\n[+] HID Prox TAG ID: .. FC: 12 CN: 3187", "hid_prox"),
    ("lf", "[+] AWID - len: 26 FC: 200 Card: 31337\n[=] Chipset detection: T55x7", "awid"),
    ("lf", "[=] Chipset detection: T55x7\n[-] No known 125 kHz tags found", "t55xx"),
    ("hf", "[-] MIFARE Classic... failed\n[+] iCLASS / Picopass CSN: 0102030405060708", "iclass"),
    ("hf", "[+] Valid ISO 14443-A tag found\n[+] MIFARE Classic 1K\n[+] Prng detection: weak", "mifare_classic"),
]
_ok = all((_cat.classify(o, b)[0] or {}).get("key") == w for b, o, w in _cases)
check("classify: no HID/iCLASS/MIFARE or AWID/T55x7 mix-ups", _ok)

print()
if fails:
    print("%d test(s) failed" % fails); sys.exit(1)
print("all tests passed")
