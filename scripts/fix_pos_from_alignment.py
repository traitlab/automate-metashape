#!/usr/bin/env python3
"""
Correct a mission's photo positions using where the photos actually aligned.

rematch_pos.py can only reorder QBase3D tags within one EXIF second, and QBase3D
wrote each photo's EXIF time from the event it assigned, so a photo given an
event from a neighbouring second stays wrong (~10-15% of photos). After
lost photos it is worse: QBase3D can pair whole stretches of photos with
events several exposures away (bciwhole_p5 mission23_izq/mission24_izq).

An aligned chunk shows where each photo really was. Camera events are ~8 m
apart and a correctly referenced camera sits ~0.3 m (the lever arm) from its
event, so an aligned camera that lies within --clear-dist of one event and at
least --separation from every other one identifies its event unambiguously.

Each photo gets, by the first rule that applies:

  1. clear        the event its aligned camera sits on (in any of the chunks
                  read; chunks that disagree make the photo not clear)
  2. neighbours   event = (photo number - first number) + shift, where shift is
                  shared by the nearest clear photos before and after it, both
                  within --max-gap photo numbers
  3. number_rule  the same formula with the mission's single shift, only when at
                  least --stable of its clear photos (and --min-clear of them)
                  share it
  4. kept         the current <mission>_POS.txt values, unchanged

An event is never given to two photos: a clear photo competing for an event is
demoted, and rules 2-3 skip events already taken.

Events come from the mission's .pgt when there is one. Without it, the QBase3D
tags are the events (each event is in exactly one tag), ordered by EXIF second
then along track; events no photo received are then invisible, which only
matters for rules 2-3. The values written for an event are its QBase3D tag
(camera centre, orientation, accuracy). The rare .pgt event no photo was tagged
with gets the .pgt position plus the mission's median lever arm, and the
orientation and accuracy of the nearest tagged event.

Writes, per mission, next to the existing POS (or into --output-dir):

  <mission>_POS_aligned.txt         same columns as <mission>_POS.txt, so
                                     addPhotos.import_reference loads it as is
  <mission>_POS_aligned_report.csv  one row per photo: rule used, event, distance
                                     from the aligned camera, moved distance

Projects are opened read-only. Run with the Metashape environment, after the
chunks are aligned (and optimized):

    python scripts/fix_pos_from_alignment.py \\
        --project /path/to/20251021_bciwhole_p5.psx \\
        /path/to/bciwhole_p5/mission*
"""

import argparse
import bisect
import collections
import csv
import glob
import math
import os
import re
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rematch_pos import read_photo  # noqa: E402

POS_HEADER = "label,lat,lon,alt,yaw,pitch,roll,sxy,sz"
PHOTO_NUMBER = re.compile(r"^P0*(\d+)\.jpg$", re.IGNORECASE)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "missions", nargs="+", help="Mission folder(s) containing *_Geotagged/<camera>/*.jpg"
    )
    parser.add_argument(
        "--project",
        action="append",
        required=True,
        help="Metashape project holding aligned chunks; repeat for several",
    )
    parser.add_argument(
        "--chunk",
        action="append",
        help="Only read chunks with this label; repeat for several (default: all aligned chunks)",
    )
    parser.add_argument("--output-dir", help="Write outputs here instead of each mission folder")
    parser.add_argument(
        "--overwrite", action="store_true", help="Replace existing _POS_aligned outputs"
    )
    parser.add_argument(
        "--clear-dist",
        type=float,
        default=1.0,
        help="Max distance (m) from aligned camera to its event (default 1.0)",
    )
    parser.add_argument(
        "--separation",
        type=float,
        default=4.0,
        help="Min distance (m) from aligned camera to any other event (default 4.0)",
    )
    parser.add_argument(
        "--max-gap",
        type=int,
        default=30,
        help="Max photo-number distance to the clear neighbours in rule 2 (default 30)",
    )
    parser.add_argument(
        "--stable",
        type=float,
        default=0.99,
        help="Share of clear photos that must share one shift for rule 3 (default 0.99)",
    )
    parser.add_argument(
        "--min-clear",
        type=int,
        default=100,
        help="Min clear photos for rule 3 (default 100)",
    )
    return parser.parse_args(argv)


# --- geometry ---------------------------------------------------------------


class Local:
    """Equirectangular metres around a reference latitude; plenty for a mission."""

    def __init__(self, lat0):
        phi = math.radians(lat0)
        self.mn = 111132.954 - 559.822 * math.cos(2 * phi)
        self.me = 111412.84 * math.cos(phi)

    def xy(self, lat, lon):
        return lon * self.me, lat * self.mn

    def latlon(self, x, y):
        return y / self.mn, x / self.me


class Grid:
    """Nearest-two lookup of points in a 2D grid."""

    def __init__(self, points, cell=10.0):
        self.cell = cell
        self.points = points
        self.cells = collections.defaultdict(list)
        for i, (x, y) in enumerate(points):
            self.cells[(int(x // cell), int(y // cell))].append(i)

    def nearest_two(self, x, y):
        """(d1, i1, d2) for the nearest point and the distance to the second nearest."""
        cx, cy = int(x // self.cell), int(y // self.cell)
        best = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for i in self.cells.get((cx + dx, cy + dy), ()):
                    px, py = self.points[i]
                    best.append((math.hypot(px - x, py - y), i))
        best.sort()
        if not best:
            return math.inf, None, math.inf
        return best[0][0], best[0][1], best[1][0] if len(best) > 1 else math.inf


# --- inputs -----------------------------------------------------------------


def read_aligned(projects, chunk_labels):
    """{photo realpath: [(chunk label, lat, lon), ...]} for every aligned camera."""
    import Metashape

    wgs84 = Metashape.CoordinateSystem("EPSG::4326")
    aligned = collections.defaultdict(list)
    for project in projects:
        doc = Metashape.Document()
        doc.open(project, read_only=True, ignore_lock=True)
        for chunk in doc.chunks:
            if chunk_labels and chunk.label not in chunk_labels:
                continue
            if not chunk.transform.matrix or chunk.crs is None:
                print(f"[fix_pos] {chunk.label}: not georeferenced, skipped")
                continue
            T = chunk.transform.matrix
            n = 0
            for cam in chunk.cameras:
                if not cam.transform or cam.photo is None:
                    continue
                geo = chunk.crs.project(T.mulp(cam.center))
                if chunk.crs.authority != "EPSG::4326":
                    geo = Metashape.CoordinateSystem.transform(geo, chunk.crs, wgs84)
                aligned[os.path.realpath(cam.photo.path)].append((chunk.label, geo.y, geo.x))
                n += 1
            print(f"[fix_pos] {os.path.basename(project)} / {chunk.label}: {n} aligned cameras")
    return aligned


def read_pgt(path):
    """[(time s, lat, lon, alt)] in log order."""
    events = []
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) >= 6 and p[0].isdigit():
                events.append((int(p[1]) / 1e6, float(p[3]), float(p[4]), float(p[5])))
    return events


def read_pos(path):
    """{photo realpath: row dict} from a <mission>_POS.txt."""
    with open(path) as f:
        return {os.path.realpath(r["label"]): r for r in csv.DictReader(f)}


def tag_from_row(row):
    def num(key):
        return float(row[key]) if row[key] != "" else None

    return {
        "lat": float(row["lat"]),
        "lon": float(row["lon"]),
        "alt": float(row["alt"]),
        "rotation": (num("yaw"), num("pitch"), num("roll")),
        "accuracy": (num("sxy"), num("sz")),
    }


def tag_from_photo(p):
    lat, lon, alt = p["tag"]
    return {
        "lat": lat,
        "lon": lon,
        "alt": alt,
        "rotation": tuple(p["rotation"]),
        "accuracy": tuple(p["accuracy"]),
    }


# --- events -----------------------------------------------------------------


def order_tags(tags, local):
    """Tags (each with 'second') in event order: EXIF second, then along track.

    QBase3D writes each photo's EXIF second from its event, so a second's tags
    are that second's events; within it the flight direction orders them.
    """
    by_second = collections.defaultdict(list)
    for t in tags:
        by_second[t["second"]].append(t)
    seconds = sorted(by_second)
    centre = {}
    for s in seconds:
        pts = [local.xy(t["lat"], t["lon"]) for t in by_second[s]]
        centre[s] = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    ordered = []
    for k, s in enumerate(seconds):
        a = centre[seconds[k - 1]] if k > 0 and seconds[k - 1] >= s - 2 else centre[s]
        b = (
            centre[seconds[k + 1]]
            if k + 1 < len(seconds) and seconds[k + 1] <= s + 2
            else centre[s]
        )
        vx, vy = b[0] - a[0], b[1] - a[1]

        def along(t, vx=vx, vy=vy):
            x, y = local.xy(t["lat"], t["lon"])
            return x * vx + y * vy

        ordered += sorted(by_second[s], key=along)
    return ordered


def events_from_pgt(pgt, tags, local, warn):
    """Event list from the .pgt, filled with the tag values each event was given."""
    raw = read_pgt(pgt)
    grid = Grid([local.xy(e[1], e[2]) for e in raw])
    events = [None] * len(raw)
    for t in tags:
        d, i, _ = grid.nearest_two(*local.xy(t["lat"], t["lon"]))
        if i is None or d > 1.0:
            warn(f"tag at {t['lat']:.7f},{t['lon']:.7f} is {d:.2f} m from any .pgt event")
            continue
        events[i] = dict(t, source="tag")

    def heading(i):
        a, b = raw[max(i - 1, 0)], raw[min(i + 1, len(raw) - 1)]
        ax, ay = local.xy(a[1], a[2])
        bx, by = local.xy(b[1], b[2])
        n = math.hypot(bx - ax, by - ay)
        return ((bx - ax) / n, (by - ay) / n) if n > 0 else (0.0, 1.0)

    # Lever arm in the flight frame (along, across, up), from the tagged events.
    along, across, up = [], [], []
    for i, e in enumerate(events):
        if e is None:
            continue
        ux, uy = heading(i)
        px, py = local.xy(raw[i][1], raw[i][2])
        tx, ty = local.xy(e["lat"], e["lon"])
        dx, dy = tx - px, ty - py
        along.append(dx * ux + dy * uy)
        across.append(-dx * uy + dy * ux)
        up.append(e["alt"] - raw[i][3])
    if along:
        arm = (statistics.median(along), statistics.median(across), statistics.median(up))
    else:
        arm = (0.0, 0.0, 0.0)

    tagged = [i for i, e in enumerate(events) if e is not None]
    for i in range(len(events)):
        if events[i] is not None:
            continue
        ux, uy = heading(i)
        px, py = local.xy(raw[i][1], raw[i][2])
        x = px + arm[0] * ux - arm[1] * uy
        y = py + arm[0] * uy + arm[1] * ux
        lat, lon = local.latlon(x, y)
        k = bisect.bisect_left(tagged, i)
        near = min(
            (
                j
                for j in (tagged[k - 1] if k > 0 else None, tagged[k] if k < len(tagged) else None)
                if j is not None
            ),
            key=lambda j: abs(j - i),
            default=None,
        )
        ref = (
            events[near]
            if near is not None
            else {"rotation": (None, None, None), "accuracy": (None, None)}
        )
        events[i] = {
            "lat": lat,
            "lon": lon,
            "alt": raw[i][3] + arm[2],
            "rotation": ref["rotation"],
            "accuracy": ref["accuracy"],
            "source": "pgt",
        }
    return events, arm


# --- assignment -------------------------------------------------------------


def assign(photos, events, aligned, local, args):
    """Set p['event'], p['rule'], p['d_event'] on every photo; return a summary."""
    grid = Grid([local.xy(e["lat"], e["lon"]) for e in events])
    numbered = [p for p in photos if p["number"] is not None]
    n0 = min(p["number"] for p in numbered) if numbered else 0

    # 1. clear photos
    for p in photos:
        p["event"], p["rule"], p["d_event"], p["chunks"] = None, "kept", None, ""
        hits = aligned.get(p["path"], [])
        p["chunks"] = ";".join(sorted({c for c, _, _ in hits}))
        clear = {}
        for _, lat, lon in hits:
            d1, i, d2 = grid.nearest_two(*local.xy(lat, lon))
            if d1 <= args.clear_dist and d2 >= args.separation:
                clear.setdefault(i, d1)
        if len(clear) == 1:
            ((i, d),) = clear.items()
            p["event"], p["rule"], p["d_event"] = i, "clear", d
        elif len(clear) > 1:
            p["rule"] = "kept"
            p["note"] = "chunks disagree"

    # An event claimed by two clear photos: keep neither.
    claims = collections.Counter(p["event"] for p in photos if p["rule"] == "clear")
    for p in photos:
        if p["rule"] == "clear" and claims[p["event"]] > 1:
            p["event"], p["rule"], p["d_event"] = None, "kept", None
            p["note"] = "event claimed twice"
    taken = {p["event"] for p in photos if p["rule"] == "clear"}

    clear = sorted(
        (p["number"], p["event"] - (p["number"] - n0)) for p in numbered if p["rule"] == "clear"
    )
    nums = [c[0] for c in clear]
    shifts = [c[1] for c in clear]

    def give(p, i, rule):
        if 0 <= i < len(events) and i not in taken:
            p["event"], p["rule"] = i, rule
            taken.add(i)
            return True
        return False

    # 2. neighbours
    for p in numbered:
        if p["rule"] != "kept" or not clear:
            continue
        j = bisect.bisect_left(nums, p["number"])
        if 0 < j < len(nums) and shifts[j - 1] == shifts[j]:
            if p["number"] - nums[j - 1] <= args.max_gap and nums[j] - p["number"] <= args.max_gap:
                give(p, p["number"] - n0 + shifts[j], "neighbours")

    # 3. number rule, only for a mission with one dominant shift
    summary = {"clear photos": len(clear)}
    if clear:
        k, count = collections.Counter(shifts).most_common(1)[0]
        share = count / len(clear)
        summary.update(shift=k, share=share)
        if len(clear) >= args.min_clear and share >= args.stable:
            for p in numbered:
                if p["rule"] == "kept":
                    give(p, p["number"] - n0 + k, "number_rule")
    return summary


# --- outputs ----------------------------------------------------------------


def fmt(value, ndigits):
    return "" if value is None else f"{value:.{ndigits}f}"


def write_outputs(photos, events, local, pos_out, report_out):
    with open(pos_out, "w") as f:
        f.write(POS_HEADER + "\n")
        for p in photos:
            v = events[p["event"]] if p["event"] is not None else p["current"]
            yaw, pitch, roll = v["rotation"]
            sxy, sz = v["accuracy"]
            f.write(
                f"{p['path']},{v['lat']:.9f},{v['lon']:.9f},{v['alt']:.4f},"
                f"{fmt(yaw, 3)},{fmt(pitch, 3)},{fmt(roll, 3)},{fmt(sxy, 4)},{fmt(sz, 4)}\n"
            )
    with open(report_out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "label",
                "number",
                "rule",
                "event",
                "event_source",
                "d_aligned_event_m",
                "moved_m",
                "chunks",
                "note",
            ]
        )
        for p in photos:
            v = events[p["event"]] if p["event"] is not None else p["current"]
            ax, ay = local.xy(v["lat"], v["lon"])
            cx, cy = local.xy(p["current"]["lat"], p["current"]["lon"])
            w.writerow(
                [
                    p["path"],
                    p["number"] if p["number"] is not None else "",
                    p["rule"],
                    p["event"] if p["event"] is not None else "",
                    events[p["event"]]["source"] if p["event"] is not None else "",
                    fmt(p["d_event"], 3),
                    f"{math.hypot(ax - cx, ay - cy):.2f}",
                    p["chunks"],
                    p.get("note", ""),
                ]
            )


# --- main -------------------------------------------------------------------


def process_mission(mission, aligned, args):
    mission = os.path.normpath(mission)
    name = os.path.basename(mission)
    out_dir = args.output_dir or mission
    pos_out = os.path.join(out_dir, f"{name}_POS_aligned.txt")
    report_out = os.path.join(out_dir, f"{name}_POS_aligned_report.csv")
    if os.path.exists(pos_out) and not args.overwrite:
        print(f"[fix_pos] {name}: {pos_out} exists, skipped (use --overwrite)")
        return

    def warn(msg):
        print(f"[fix_pos] {name}: WARNING {msg}")

    files = sorted(glob.glob(os.path.join(mission, "*_Geotagged", "*", "*.[jJ][pP][gG]")))
    if not files:
        print(f"[fix_pos] {name}: no geotagged photos, skipped")
        return
    pos_path = os.path.join(mission, f"{name}_POS.txt")
    pgt = sorted(glob.glob(os.path.join(mission, "*.pgt")))
    current = read_pos(pos_path) if os.path.exists(pos_path) else {}

    # The EXIF header is only needed to order tags without a .pgt, or when there
    # is no POS to take the current values from.
    need_exif = not pgt or not current
    photos = []
    for f in files:
        path = os.path.realpath(f)
        exif = read_photo(f) if need_exif else None
        if path in current:
            cur = tag_from_row(current[path])
        elif exif is not None:
            cur = tag_from_photo(exif)
        else:
            warn(f"{os.path.basename(f)} has no position, left out")
            continue
        m = PHOTO_NUMBER.match(os.path.basename(f))
        photos.append(
            {
                "path": path,
                "number": int(m.group(1)) if m else None,
                "current": cur,
                "second": exif["second"] if exif else None,
            }
        )
    photos.sort(key=lambda p: (p["number"] is None, p["number"] or 0, p["path"]))
    local = Local(photos[0]["current"]["lat"])

    # Tag values: the current POS is a permutation of the QBase3D tags, so its
    # rows are the same set of events.
    tags = [dict(p["current"], second=p["second"]) for p in photos]
    if pgt:
        events, arm = events_from_pgt(pgt[0], tags, local, warn)
        source = (
            f"{os.path.basename(pgt[0])} ({len(events)} events, lever arm along {arm[0]:+.2f} m)"
        )
    else:
        events = order_tags(tags, local)
        for e in events:
            e["source"] = "tag"
        source = f"QBase3D tags ({len(events)} events, no .pgt)"

    summary = assign(photos, events, aligned, local, args)
    os.makedirs(out_dir, exist_ok=True)
    write_outputs(photos, events, local, pos_out, report_out)

    rules = collections.Counter(p["rule"] for p in photos)
    moved = 0
    for p in photos:
        if p["event"] is None:
            continue
        e = events[p["event"]]
        ax, ay = local.xy(e["lat"], e["lon"])
        cx, cy = local.xy(p["current"]["lat"], p["current"]["lon"])
        moved += math.hypot(ax - cx, ay - cy) > 1.0
    shift = (
        f"dominant shift {summary['shift']:+d} for {100 * summary['share']:.1f}% of clear photos"
        if "shift" in summary
        else "no clear photos"
    )
    print(
        f"[fix_pos] {name}: {len(photos)} photos from {source}; "
        + ", ".join(f"{r} {rules[r]}" for r in ("clear", "neighbours", "number_rule", "kept"))
        + f"; {moved} moved >1 m; {shift} -> {pos_out}"
    )


def main(argv):
    args = parse_args(argv)
    aligned = read_aligned(args.project, set(args.chunk or ()))
    for mission in args.missions:
        process_mission(mission, aligned, args)


if __name__ == "__main__":
    main(sys.argv[1:])
