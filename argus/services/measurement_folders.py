# Copy of epik8-sparc config/cronjobs/argus-measurements/measurements.py: keep the two identical (diff them).
"""Parse one SPARC run day saved by the MATLAB measurement tools.

Reads <root>/<yyyy_mm_dd>/ (FolderList.txt, Energy/, Spot/, Emittance/, WorkingPoints/,
plain image folders) and produces, for ARGUS, one JSON document with:

  - acquisitions: every acquisition with info.txt, scan, machine snapshot and results
  - timeline:     acquisitions in time order, one line each
  - series:       consecutive acquisitions of the same type on the same screen
  - changes:      what the operators changed between consecutive acquisitions
  - best:         best result of the day per screen (min emittance, min spot)
  - warnings:     everything that was missing or unreadable

Only text and xlsx files are read; images (tiff) and MATLAB files (.mat, .fig) are never
opened. Standard library only.

Robustness: a missing day, folder or file, or a malformed line, becomes a warning, never
an exception. The scan runs in a worker thread under a deadline (--timeout): if the data
share stops answering, what was collected so far is written with "status": "timeout".
The exit code is 0 unless the arguments are wrong, so a cron job never fails on data.

Usage:
  measurements.py --day 2026_11_03                       # JSON to stdout
  measurements.py --day 2026-11-03 --out day.json --docs docs/   # plus one JSON per acquisition
  measurements.py --day today --format text              # readable summary
"""

import argparse
import datetime as dt
import json
import math
import os
import re
import stat
import sys
import threading
import time
import zipfile
import xml.etree.ElementTree as ET

DEFAULT_ROOT = os.environ.get("SPARC_DATA_ROOT", "/nfs/data")
MAX_TEXT_BYTES = 2 * 1024 * 1024        # a snapshot file is a few kB: anything bigger is not ours
TIME_RE = re.compile(r"^(\d{2})h_(\d{2})m_(\d{2})s$")
ELAB_RE = re.compile(r"^(\d{2}h_\d{2}m_\d{2}s)_(Elab\w*)$")
TYPED = ("Energy", "Spot", "Emittance")  # <Type>/<Screen>/<time>
SNAPSHOT_FILES = ("MAG", "RFSP", "LLRF", "KLOOP", "MRF", "ICP", "MOT", "BCM", "BPM", "VAC", "CHL")

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Rome")
except Exception:                         # no tzdata in the image: naive local times
    TZ = None


class Ctx:
    """Collected state, shared with the main thread so a timeout can still report."""

    def __init__(self, root, day):
        self.root = root
        self.day = day
        self.warnings = []
        self.acquisitions = {}
        self.phase = "start"

    def warn(self, where, msg):
        self.warnings.append({"where": where, "msg": str(msg)[:300]})


# ── low-level readers: never raise ──────────────────────────────────────────

def read_text(ctx, path, required=False):
    """Return the file text, or None. Handles UTF-8, UTF-16 and stray NULs."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):        # a FIFO or device would block open() forever
            ctx.warn(path, "not a regular file")
            return None
        size = st.st_size
        if size > MAX_TEXT_BYTES:
            ctx.warn(path, f"skipped: {size} bytes")
            return None
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        if required:
            ctx.warn(path, "missing")
        return None
    except OSError as e:
        ctx.warn(path, f"unreadable: {e}")
        return None
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
        if text.count("�") > max(8, len(text) // 50):   # not UTF-8: Latin-1 or binary
            latin = raw.decode("latin-1")
            printable = sum(ch.isprintable() or ch in "\t\n\r" for ch in latin)
            if printable < 0.95 * len(latin):
                ctx.warn(path, "binary content, skipped")
                return None
            text = latin
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def num(s):
    """Number from a cell, or the stripped string; NaN and blanks become None."""
    if s is None:
        return None
    s = s.strip()
    if s == "" or s.lower() in ("nan", "none"):
        return None
    try:
        v = float(s)
    except ValueError:
        return s
    if math.isnan(v) or math.isinf(v):
        return None
    if v.is_integer() and "." not in s and "e" not in s.lower():
        return int(v)
    return float(f"{v:.12g}")                # 0.7999999999999999 (xlsx) -> 0.8


def read_tsv(ctx, path, required=False):
    """Tab-separated file with a header row -> list of dicts (short rows padded)."""
    text = read_text(ctx, path, required)
    if text is None:
        return None
    lines = [l for l in text.split("\n") if l.strip()]
    if not lines:
        ctx.warn(path, "empty")
        return None
    head = [h.strip() for h in lines[0].split("\t")]
    rows = []
    for l in lines[1:]:
        cells = l.split("\t")
        rows.append({h: num(cells[i]) if i < len(cells) else None for i, h in enumerate(head) if h})
    return rows


def read_kv(ctx, path, required=False):
    """Key<TAB>value file (info.txt, EnergySimple.txt) -> dict."""
    text = read_text(ctx, path, required)
    if text is None:
        return None
    out = {}
    for l in text.split("\n"):
        if not l.strip():
            continue
        k, _, v = l.partition("\t")
        out[k.strip().rstrip(":")] = num(v)
    return out


def read_xlsx_rows(ctx, path):
    """First sheet of an xlsx as a list of rows (list of cell values). No openpyxl."""
    if not os.path.exists(path):
        return None
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            shared = []
            if "xl/sharedStrings.xml" in names:
                for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                    shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
            sheet = next((n for n in sorted(names) if n.startswith("xl/worksheets/sheet")), None)
            if sheet is None:
                ctx.warn(path, "no worksheet")
                return None
            rows = []
            for r in ET.fromstring(z.read(sheet)).iter(f"{{{ns['m']}}}row"):
                row = []
                for c in r.findall("m:c", ns):
                    v = c.find("m:v", ns)
                    val = v.text if v is not None else None
                    if c.get("t") == "s" and val is not None:
                        try:
                            val = shared[int(val)]
                        except (ValueError, IndexError):
                            pass
                    elif c.get("t") == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{{{ns['m']}}}t"))
                    row.append(num(val) if isinstance(val, str) else val)
                rows.append(row)
            return rows
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError) as e:
        ctx.warn(path, f"unreadable xlsx: {e}")
        return None


def listdir(ctx, path, required=False):
    try:
        return sorted(os.listdir(path))
    except FileNotFoundError:
        if required:
            ctx.warn(path, "missing")
        return []
    except OSError as e:
        ctx.warn(path, f"unlistable: {e}")
        return []


def isdir(path):
    try:
        return os.path.isdir(path)
    except OSError:
        return False


# ── domain parsers ──────────────────────────────────────────────────────────

def parse_scan(ctx, path):
    """ScanData.xlsx: header row [Device, DevValues, PosFolder] or a transposed layout."""
    rows = read_xlsx_rows(ctx, path)
    if not rows:
        return None
    scan = {"device": None, "steps": []}
    try:
        head = [str(c).strip() if c is not None else "" for c in rows[0]]
        if "Device" in head:
            i_dev = head.index("Device")
            i_val = head.index("DevValues") if "DevValues" in head else None
            i_pos = head.index("PosFolder") if "PosFolder" in head else None
            for r in rows[1:]:
                get = lambda i: r[i] if i is not None and i < len(r) else None
                if scan["device"] is None and get(i_dev):
                    scan["device"] = get(i_dev)
                pos = get(i_pos)
                if pos is not None or get(i_val) is not None:
                    scan["steps"].append({"value": get(i_val),
                                          "pos": os.path.basename(str(pos)) if pos else None})
        else:                               # transposed: first column holds the labels
            table = {str(r[0]).strip(): r[1:] for r in rows if r and r[0] is not None}
            scan["device"] = (table.get("Device") or [None])[0]
            vals, poss = table.get("DevValues", []), table.get("PosFolder", [])
            for i in range(max(len(vals), len(poss))):
                pos = poss[i] if i < len(poss) else None
                scan["steps"].append({"value": vals[i] if i < len(vals) else None,
                                      "pos": os.path.basename(str(pos)) if pos else None})
    except Exception as e:                  # odd layouts must not stop the day
        ctx.warn(path, f"unexpected layout: {e}")
    return scan


def parse_snapshot(ctx, folder):
    """Machine snapshot written by MATLAB next to each acquisition, compacted by name."""
    snap = {}
    for name in SNAPSHOT_FILES:
        rows = read_tsv(ctx, os.path.join(folder, name + ".txt"))
        if not rows:
            continue
        try:
            if name == "MAG":
                snap[name] = {r.get("Name"): {"rb": r.get("Readout"), "sp": r.get("SetPoint"), "on": r.get("Status")} for r in rows if r.get("Name")}
            elif name == "RFSP":
                snap[name] = {r.get("Line"): {k: r.get(k) for k in ("Power", "Phase", "AmpFdbk", "PhsFdbk", "Status")} for r in rows if r.get("Line")}
            elif name == "LLRF":
                snap[name] = {r.get("Name"): {"power": r.get("Power"), "phase": r.get("Phase"), "pv": f"{r.get('Line')}:{r.get('Channel')}"}
                              for r in rows if r.get("Name") and r.get("Name") != "NC"}
            elif name == "MRF":
                snap[name] = {f"{r.get('Receiver')}:{r.get('Label') or r.get('Name')}": {"delay": r.get("Delay"), "width": r.get("Width"), "on": r.get("Status")}
                              for r in rows if r.get("Name") not in (None, "NONE")}
            elif name == "ICP":
                snap[name] = {r.get("Name"): r.get("Value") for r in rows if r.get("Name")}
            elif name == "MOT":
                snap[name] = {r.get("Name"): r.get("Position") for r in rows if r.get("Name")}
            elif name == "BCM":
                snap[name] = {r.get("Name"): r.get("Charge") for r in rows if r.get("Name")}
            elif name == "BPM":
                snap[name] = {r.get("Name"): {"x": r.get("X"), "y": r.get("Y"), "sum": r.get("Sum")} for r in rows if r.get("Name")}
            elif name in ("VAC", "CHL", "KLOOP"):
                snap[name] = {r.get("Name"): r.get("Value") for r in rows if r.get("Name")}
        except Exception as e:
            ctx.warn(os.path.join(folder, name + ".txt"), f"unexpected content: {e}")
    return snap


def parse_summary(ctx, path):
    """SummaryResults.txt: blocks 'posNNN' + table Calc/Axis/Name/Val/Err -> {pos: {...}}."""
    text = read_text(ctx, path)
    if text is None:
        return None
    out, pos = {}, "pos001"
    for l in text.split("\n"):
        s = l.strip()
        if not s or s.startswith("Calc"):
            continue
        if re.match(r"^pos\d+$", s):
            pos = s
            continue
        c = [x.strip() for x in l.split("\t")]
        if len(c) >= 4:
            key = f"{c[0].lower()}_{c[1].lower()}_{c[2].lower()}"          # rms_x_width
            out.setdefault(pos, {})[key] = num(c[3])
            if len(c) >= 5:
                out[pos][key + "_err"] = num(c[4])
    return out or None


def parse_emittance(ctx, path):
    """EmittanceResults.txt -> {X: {alpha, beta, gemit_um, nemit_um, spot_um, ...}, backtrack_at, energy_mev}."""
    text = read_text(ctx, path)
    if text is None:
        return None
    out = {}
    for l in text.split("\n"):
        c = [x.strip() for x in l.split("\t")]
        if len(c) >= 3 and c[0] in ("X", "Y") and c[1] not in ("Label",):
            val = num(c[2])
            err, unit = None, None
            if isinstance(val, str) and len(val.split()) == 2:      # "552.03 um": value and unit in one cell
                val, unit = num(val.split()[0]), val.split()[1]
            if len(c) >= 4:
                parts = c[3].split()
                if parts:
                    err = num(parts[0])
                    if not isinstance(err, (int, float)):   # "spot 375.698 um": no error
                        err, unit = None, unit or parts[0]
                    elif len(parts) > 1:
                        unit = parts[1]
            if len(c) >= 5 and c[4]:
                unit = c[4]
            key = c[1] + (f"_{unit}" if unit else "")
            d = out.setdefault(c[0], {})
            d[key] = val
            if err is not None:
                d[key + "_err"] = err
        elif l.startswith("Back-tracking"):
            out["backtrack_at"] = l.split("@", 1)[-1].strip() or None
        elif c[0] in ("Energy:", "Spread:") and len(c) >= 2:
            out[c[0].rstrip(":").lower() + "_mev"] = num(c[1])
    return out or None


def parse_results(ctx, folder):
    res = {}
    if os.path.exists(os.path.join(folder, "EmittanceResults.txt")):
        res["emittance"] = parse_emittance(ctx, os.path.join(folder, "EmittanceResults.txt"))
    if os.path.exists(os.path.join(folder, "SummaryResults.txt")):
        res["spots"] = parse_summary(ctx, os.path.join(folder, "SummaryResults.txt"))
    if os.path.exists(os.path.join(folder, "GunSummaryResults.txt")):
        rows = read_tsv(ctx, os.path.join(folder, "GunSummaryResults.txt"))
        if rows:
            res["gun_energy"] = rows
    if os.path.exists(os.path.join(folder, "EnergySimple.txt")):
        res["energy"] = read_kv(ctx, os.path.join(folder, "EnergySimple.txt"))
    return {k: v for k, v in res.items() if v}


# ── day scan ────────────────────────────────────────────────────────────────

def clean_comment(c):
    """Decode comments written from a multi-row MATLAB char matrix.

    MATLAB flattens a k-row char matrix column by column, padding short rows with
    spaces, so 'Scan AC2' over 'Solenoid scan ...' becomes 'SScoalne nAoCi2d   s c a n'.
    Rows are recovered as c[i::k]. Returns (text, decoded_flag).
    """
    if not c:
        return None, False
    c = c.strip(" ,")
    if not c:
        return None, False
    if re.search(r"(?:\S ){6,}", c):           # the padding of a shorter row shows as 'x x x'
        for k in (2, 3, 4):
            raw = c + " " * (-len(c) % k)          # trailing pad may have been stripped
            rows = [raw[i::k].strip() for i in range(k)]
            if all(rows) and not any(re.search(r"(?:\S ){6,}", r) for r in rows):
                return " / ".join(rows), True
    return c, False


def parse_folderlist(ctx, daydir):
    """FolderList.txt -> {(relpath, time): comment}."""
    text = read_text(ctx, os.path.join(daydir, "FolderList.txt"))
    if text is None:
        ctx.warn(os.path.join(daydir, "FolderList.txt"), "missing: acquisitions found from folders only")
        return {}
    out = {}
    for n, l in enumerate(text.split("\n"), 1):
        m = re.match(r"^\s*(\d{2}h_\d{2}m_\d{2}s)\s*:\s*([^,]*)(?:,(.*))?$", l)
        if not m:
            if l.strip():
                ctx.warn(f"FolderList.txt:{n}", "unparsed line")
            continue
        out[(m.group(2).strip(), m.group(1))] = (m.group(3) or "").strip()
    return out


def acq_time(day, t):
    m = TIME_RE.match(t)
    if not m:
        return None
    try:
        d = dt.datetime.strptime(day, "%Y_%m_%d").replace(hour=int(m[1]), minute=int(m[2]), second=int(m[3]))
        return (d.replace(tzinfo=TZ) if TZ else d).isoformat()
    except ValueError:
        return None


def discover(ctx, daydir):
    """Find acquisition folders: <Type>/<Screen>/<time>, WorkingPoints/<time>, <Screen>/<time>."""
    found = {}   # (relpath, time) -> {"raw": path|None, "elab": [(kind, path)]}
    for top in listdir(ctx, daydir, required=True):
        topdir = os.path.join(daydir, top)
        if not isdir(topdir):
            continue
        if top in TYPED:
            groups = [(f"{top}/{s}", os.path.join(topdir, s)) for s in listdir(ctx, topdir) if isdir(os.path.join(topdir, s))]
        else:
            groups = [(top, topdir)]
        for rel, gdir in groups:
            for name in listdir(ctx, gdir):
                if TIME_RE.match(name):
                    found.setdefault((rel, name), {"raw": None, "elab": []})["raw"] = os.path.join(gdir, name)
                else:
                    m = ELAB_RE.match(name)
                    if m:
                        found.setdefault((rel, m[1]), {"raw": None, "elab": []})["elab"].append((m[2], os.path.join(gdir, name)))
    return found


def build_acquisition(ctx, key, where, comment_raw):
    rel, t = key
    parts = rel.split("/")
    if parts[0] in TYPED:
        kind, screen = parts[0], parts[1] if len(parts) > 1 else None
    elif parts[0] == "WorkingPoints":
        kind, screen = "WorkingPoint", None
    else:
        kind, screen = "Images", parts[0]
    axis = None
    if kind == "Emittance" and screen and "_" in screen:
        screen, axis = screen.rsplit("_", 1)
    acq = {"id": f"{ctx.day}/{rel}/{t}", "time": acq_time(ctx.day, t), "hms": t.replace("h_", ":").replace("m_", ":").rstrip("s"),
           "type": kind, "screen": screen, "axis": axis, "path": f"{rel}/{t}", "in_index": comment_raw is not None}
    comment, decoded = clean_comment(comment_raw)
    raw = where["raw"] if where else None
    if raw is None:
        acq["status"] = "missing"
        ctx.warn(acq["path"], "listed in FolderList.txt but folder not found")
    else:
        info = read_kv(ctx, os.path.join(raw, "info.txt"), required=kind not in ("WorkingPoint", "Images"))
        if info:
            acq["info"] = info
            if info.get("UserComment"):
                comment_raw = str(info["UserComment"])
                comment, decoded = clean_comment(comment_raw)
        names = listdir(ctx, raw)
        positions = [n for n in names if re.match(r"^pos\d+$", n)]
        if positions:
            acq["positions"] = len(positions)
        if "ScanData.xlsx" in names:
            acq["scan"] = parse_scan(ctx, os.path.join(raw, "ScanData.xlsx"))
        snap = parse_snapshot(ctx, raw)
        if snap:
            acq["snapshot"] = snap
        if kind == "Images":
            acq["images"] = sum(1 for n in names if n.lower().endswith((".tif", ".tiff")))
    acq["comment"] = comment
    if decoded:
        acq["comment_raw"] = comment_raw      # keep the original next to the decoded text
    elabs = (where or {}).get("elab", [])
    if elabs:
        acq["analysis"] = []
        for kind_e, path in sorted(elabs):
            r = parse_results(ctx, path)
            acq["analysis"].append({"kind": kind_e, "results": r})
            if not r:
                ctx.warn(f"{rel}/{t}_{kind_e}", "analysis folder without readable results")
    if kind in TYPED:
        acq["analysed"] = any(a["results"] for a in acq.get("analysis", []))
    if kind == "Emittance" and acq.get("analysis") and not any(
            (a["results"] or {}).get("emittance") for a in acq["analysis"]):
        ctx.warn(acq["path"], "emittance analysis without EmittanceResults: only spot sizes")
    acq.setdefault("status", "ok")
    return acq


def scan_day(ctx):
    daydir = os.path.join(ctx.root, ctx.day)
    ctx.phase = "index"
    if not isdir(daydir):
        ctx.warn(daydir, "day folder not found")
        return
    index = parse_folderlist(ctx, daydir)
    ctx.phase = "discover"
    found = discover(ctx, daydir)
    ctx.phase = "acquisitions"
    keys = sorted(set(index) | set(found), key=lambda k: (k[1], k[0]))
    for k in keys:
        try:
            a = build_acquisition(ctx, k, found.get(k), index.get(k))
        except Exception as e:                        # last-resort guard: one bad folder, not the day
            ctx.warn("/".join(k), f"failed: {type(e).__name__}: {e}")
            a = {"id": f"{ctx.day}/{k[0]}/{k[1]}", "path": f"{k[0]}/{k[1]}", "status": "error"}
        ctx.acquisitions[a["id"]] = a
    ctx.phase = "done"


# ── day-level analysis ──────────────────────────────────────────────────────

def _changed(a, b, rel=1e-4, abs_=1e-6):
    if a is None or b is None:              # unread in one snapshot: not an operator change
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) > max(abs_, rel * max(abs(a), abs(b)))
    return a != b


# Only what an operator sets: readbacks and monitors drift by themselves and would bury
# the real changes (laser energy meters ALAS*/CPRLAS/SHGLAS/SLD*, loop error vectors, and the
# klystron loops' working point KLn_WP, which autoset moves; KLn_WP_EN stays: a person sets it).
ICP_SETTINGS = re.compile(r"^(CATLAS|EOSLAS|CMBLAS|PLAVOLT|PLASWT|DEFDIR|DEFPOW|CAMLIGHT)")
KLOOP_MONITORS = re.compile(r"((CORR|ERR|ERROR)(_VEC|_AVG)?|_WP)$")


def diff_snapshots(s1, s2):
    """Operator changes between two snapshots: setpoints, timing, motors, shutters."""
    out = []
    pick = {
        "MAG": (lambda v: v.get("sp") if isinstance(v, dict) else None, None),
        "RFSP": (lambda v: v, None),
        "MRF": (lambda v: v, None),
        "MOT": (lambda v: v, None),
        "ICP": (lambda v: v, lambda n: bool(ICP_SETTINGS.match(str(n)))),
        "KLOOP": (lambda v: v, lambda n: not KLOOP_MONITORS.search(str(n))),
    }
    for group, (get, keep) in pick.items():
        a, b = (s1 or {}).get(group) or {}, (s2 or {}).get(group) or {}
        for name in sorted(set(a) & set(b), key=str):
            if keep and not keep(name):
                continue
            va, vb = get(a[name]), get(b[name])
            if isinstance(va, dict) and isinstance(vb, dict):
                for f in sorted(set(va) & set(vb)):
                    if _changed(va[f], vb[f]):
                        out.append({"group": group, "name": f"{name}.{f}", "from": va[f], "to": vb[f]})
            elif _changed(va, vb):
                out.append({"group": group, "name": name, "from": va, "to": vb})
    return out


def headline(a):
    """One number that says how the acquisition went, if any."""
    for an in a.get("analysis", []):
        r = an.get("results") or {}
        em = r.get("emittance") or {}
        for ax in ("X", "Y"):
            if ax in em and em[ax].get("nemit_um") is not None:
                return {"nemit_um": em[ax]["nemit_um"], "nemit_err": em[ax].get("nemit_um_err"), "axis": ax}
        if r.get("energy", {}).get("Energy"):
            return {"energy_mev": r["energy"]["Energy"]}
        spots = r.get("spots") or {}
        if spots:
            widths = [(p, v.get("rms_x_width"), v.get("rms_y_width")) for p, v in spots.items()]
            widths = [w for w in widths if isinstance(w[1], (int, float)) and isinstance(w[2], (int, float))]
            if widths:
                p, wx, wy = min(widths, key=lambda w: w[1] * w[2])
                return {"rms_x_mm": wx, "rms_y_mm": wy, "best_pos": p}
    return None


def summarize(ctx):
    acqs = sorted(ctx.acquisitions.values(), key=lambda a: (a.get("time") or "", a.get("path", "")))
    timeline, series = [], []
    for a in acqs:
        h = headline(a)
        a["headline"] = h
        scan = a.get("scan") or {}
        timeline.append({"hms": a.get("hms"), "type": a.get("type"), "screen": a.get("screen"), "axis": a.get("axis"),
                         "comment": a.get("comment"), "scan_device": scan.get("device"),
                         "analysed": a.get("analysed"), "headline": h, "status": a.get("status"), "id": a.get("id")})
        key = (a.get("type"), a.get("screen"), a.get("axis"))
        if series and series[-1]["key"] == key:
            series[-1]["ids"].append(a["id"])
        else:
            series.append({"key": key, "ids": [a["id"]]})

    # changes between consecutive snapshots (any type): what the operators touched
    changes, prev = [], None
    for a in acqs:
        snap = a.get("snapshot")
        if not snap:
            continue
        if prev is not None:
            d = diff_snapshots(prev["snapshot"], snap)
            if d:
                changes.append({"between": [prev["id"], a["id"]], "at": a.get("hms"), "changes": d})
        prev = a

    best = {}
    for a in acqs:
        h = a.get("headline") or {}
        key = f"{a.get('type')}/{a.get('screen')}" + (f"_{a['axis']}" if a.get("axis") else "")
        if "nemit_um" in h and (key not in best or h["nemit_um"] < best[key]["nemit_um"]):
            best[key] = {"nemit_um": h["nemit_um"], "nemit_err": h.get("nemit_err"), "axis": h.get("axis"),
                         "id": a["id"], "hms": a.get("hms")}
        elif "rms_x_mm" in h:
            area = h["rms_x_mm"] * h["rms_y_mm"]
            if key not in best or area < best[key]["_area"]:
                best[key] = {"rms_x_mm": h["rms_x_mm"], "rms_y_mm": h["rms_y_mm"], "best_pos": h.get("best_pos"),
                         "id": a["id"], "hms": a.get("hms"), "_area": area}
    for v in best.values():
        v.pop("_area", None)

    out_series = []
    for s in series:
        t, scr, ax = s["key"]
        first = ctx.acquisitions[s["ids"][0]]
        last = ctx.acquisitions[s["ids"][-1]]
        out_series.append({"type": t, "screen": scr, "axis": ax, "from": first.get("hms"), "to": last.get("hms"),
                           "count": len(s["ids"]), "ids": s["ids"]})
    not_analysed = [a["id"] for a in acqs if a.get("analysed") is False]
    return timeline, out_series, changes, best, not_analysed


def run(root, day, timeout):
    ctx = Ctx(root, day)
    worker = threading.Thread(target=scan_day, args=(ctx,), daemon=True)
    t0 = time.monotonic()
    worker.start()
    worker.join(timeout)
    status = "ok"
    if worker.is_alive():
        status = "timeout"
        ctx.warn(os.path.join(root, day), f"scan stopped after {timeout}s in phase '{ctx.phase}': partial result")
    elif not isdir(os.path.join(root, day)):
        status = "missing"
    # Copy so a still-running worker cannot change the dict while we summarize.
    snapshot_ctx = Ctx(root, day)
    snapshot_ctx.acquisitions = dict(ctx.acquisitions)
    snapshot_ctx.warnings = list(ctx.warnings)
    try:
        timeline, series, changes, best, not_analysed = summarize(snapshot_ctx)
    except Exception as e:
        snapshot_ctx.warn("summary", f"failed: {type(e).__name__}: {e}")
        timeline, series, changes, best, not_analysed = [], [], [], {}, []
    if status == "ok" and not snapshot_ctx.acquisitions:
        status = "empty"
    return {
        "day": day, "root": root, "status": status,
        "generated": dt.datetime.now(TZ).isoformat() if TZ else dt.datetime.now().isoformat(),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "counts": {"acquisitions": len(snapshot_ctx.acquisitions), "not_analysed": len(not_analysed),
                   "warnings": len(snapshot_ctx.warnings)},
        "timeline": timeline, "series": series, "changes": changes, "best": best,
        "not_analysed": not_analysed, "warnings": snapshot_ctx.warnings,
        "acquisitions": list(snapshot_ctx.acquisitions.values()),
    }


# ── output ──────────────────────────────────────────────────────────────────

def fmt_headline(h):
    if not h:
        return ""
    if "nemit_um" in h:
        e = f" ± {h['nemit_err']:.2f}" if isinstance(h.get("nemit_err"), (int, float)) else ""
        return f"εn{h['axis'].lower()} = {h['nemit_um']:.2f}{e} µm"
    if "energy_mev" in h:
        return f"E = {h['energy_mev']} MeV"
    if "rms_x_mm" in h:
        return f"σx = {h['rms_x_mm']*1000:.0f} µm, σy = {h['rms_y_mm']*1000:.0f} µm ({h['best_pos']})"
    return ""


def to_text(r):
    L = [f"SPARC measurements {r['day']}: {r['status']}, {r['counts']['acquisitions']} acquisitions, "
         f"{r['counts']['not_analysed']} not analysed, {r['counts']['warnings']} warnings ({r['elapsed_s']} s)", ""]
    L.append("Series")
    for s in r["series"]:
        where = (s["screen"] or "") + (f" {s['axis']}" if s["axis"] else "")
        L.append(f"  {s['from']}-{s['to']}  {s['type']:<12} {where:<10} x{s['count']}")
    L += ["", "Timeline"]
    for t in r["timeline"]:
        where = (t["screen"] or "") + (f" {t['axis']}" if t["axis"] else "")
        flag = "" if t["analysed"] in (None, True) else "  [not analysed]"
        scan = f" scan {t['scan_device']}" if t["scan_device"] else ""
        L.append(f"  {t['hms']}  {t['type']:<12} {where:<10} {fmt_headline(t['headline'])}{scan}"
                 f"{('  — ' + t['comment']) if t['comment'] else ''}{flag}")
    L += ["", "Best of the day"]
    for k, v in sorted(r["best"].items()):
        L.append(f"  {k:<22} {fmt_headline(v)}  at {v['hms']}")
    L += ["", "Operator changes between acquisitions"]
    for c in r["changes"]:
        items = ", ".join(f"{x['name']} {x['from']}→{x['to']}" for x in c["changes"][:6])
        more = f" (+{len(c['changes']) - 6})" if len(c["changes"]) > 6 else ""
        L.append(f"  {c['at']}  {items}{more}")
    if r["warnings"]:
        L += ["", "Warnings"]
        for w in r["warnings"][:30]:
            L.append(f"  {w['where']}: {w['msg']}")
        if len(r["warnings"]) > 30:
            L.append(f"  ... {len(r['warnings']) - 30} more")
    return "\n".join(L)


def parse_day(s):
    if s in ("today", "yesterday"):
        d = dt.date.today() - dt.timedelta(days=1 if s == "yesterday" else 0)
        return d.strftime("%Y_%m_%d")
    for f in ("%Y_%m_%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s, f).strftime("%Y_%m_%d")
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"bad day '{s}': use yyyy_mm_dd, yyyy-mm-dd, today or yesterday")


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--day", type=parse_day, default="today")
    ap.add_argument("--root", default=DEFAULT_ROOT, help=f"data share (default {DEFAULT_ROOT}, env SPARC_DATA_ROOT)")
    ap.add_argument("--timeout", type=float, default=120, help="seconds before returning a partial result")
    ap.add_argument("--format", choices=["json", "text"], default="json")
    ap.add_argument("--out", help="write the day document here instead of stdout")
    ap.add_argument("--docs", help="also write one JSON per acquisition in this folder (Knowledge Hub upload)")
    a = ap.parse_args(argv)

    result = run(a.root, a.day, a.timeout)
    try:
        body = to_text(result) if a.format == "text" else json.dumps(result, ensure_ascii=False, indent=1, default=str)
    except Exception as e:                    # never lose the run on a formatting bug
        body = json.dumps({"day": a.day, "status": "error", "error": f"{type(e).__name__}: {e}"})
    try:
        if a.out:
            os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
            with open(a.out + ".tmp", "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(a.out + ".tmp", a.out)
        else:
            sys.stdout.write(body + "\n")
        if a.docs:
            os.makedirs(a.docs, exist_ok=True)
            for acq in result["acquisitions"]:
                name = re.sub(r"[^A-Za-z0-9_.-]+", "_", acq.get("id", "unknown")) + ".json"
                write_json(os.path.join(a.docs, name), {"type": "Measurement", "facility": "sparc", **acq})
    except OSError as e:
        sys.stderr.write(f"measurements: cannot write output: {e}\n")
    sys.stdout.flush()
    # os._exit: do not wait for a worker thread stuck on a dead NFS server.
    os._exit(0)


if __name__ == "__main__":
    main()
