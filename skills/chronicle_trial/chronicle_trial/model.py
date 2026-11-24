"""Chronicle <-> Asana mapping for the trial. Pure functions, no I/O.

Chronicle has no client -> project -> task tree. It has two flat lists a worker picks from:
  * Cost centre: name, code, Latitude/Longitude, Ringfence (geofence radius), Custom1-5, Archived.
    One cost centre plays the part of a Jibble project AND its location.
  * Activity: name, code, Archived.
Time comes back as WorkRecords already paired into blocks: EmployeeId, StartTime, EndTime, DurationMins,
CostCentreId, ActivityId.

The link back to Asana is written into the cost centre's Custom1 as 'asana:<task gid>', so it survives
renames and is never guessed from a name.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from .shared import canonical_activity, choose_subtask

LINK_RE = re.compile(r"^asana:(\d+)$")
PART_RE = re.compile(r"^(\d{4})\.(\d{3,4})\.([^.]+)\.")
MACHINING_JOB_RE = re.compile(r"off\s+(\d{4})\s*\.", re.I)
JOB_RE = re.compile(r"^\s*(\d{4})\b")

# Fields whose values are safe to print in a probe report (enums, flags, units). Everything else is
# reported only as "how many rows have it filled", never by value: names, emails, NI numbers, dates
# of birth, addresses and coordinates must not reach a log.
SAFE_VALUE_FIELDS = {
    "AbsenceType", "AbsenceTypeId", "Archived", "AutoClockOutAfter", "AUT_ClockIn_Enabled",
    "AUT_ClockOut_Enabled", "ClockingDevice", "ClockingDeviceDisplay", "ClockingType", "ClockingTypeDisplay",
    "CountsTowardsOvertime", "GP_ChangeActivity", "IsBreak", "IsContracted", "IsJobAndFinish", "Offsite",
    "OutOfBounds", "OvertimeStatus", "OvertimeType", "Paid", "PayFrequency", "PayType", "PersonTypeId",
    "PinOnly", "RestDay", "Ringfence", "Status", "TimeZone", "TS_ChangeActivity", "UseJobAndFinish",
}


# -- probe ---------------------------------------------------------------------------
def shape(rows: list[dict], max_values: int = 15) -> dict:
    """How a collection looks, without its contents: row count, per-field fill count and JSON types,
    and value counts for SAFE_VALUE_FIELDS only."""
    fields: dict[str, dict] = {}
    for r in rows:
        for k, v in r.items():
            f = fields.setdefault(k, {"filled": 0, "types": set(), "values": {}})
            if v not in (None, "", [], {}):
                f["filled"] += 1
            f["types"].add(type(v).__name__)
            if k in SAFE_VALUE_FIELDS and v is not None:
                key = str(v)
                if key in f["values"] or len(f["values"]) < max_values:
                    f["values"][key] = f["values"].get(key, 0) + 1
    out = {"rows": len(rows), "fields": {}}
    for k in sorted(fields):
        f = fields[k]
        entry = {"filled": f["filled"], "types": sorted(f["types"])}
        if f["values"]:
            entry["values"] = dict(sorted(f["values"].items()))
        out["fields"][k] = entry
    return out


def text_lengths(rows: list[dict], field: str) -> dict:
    """Longest and shortest value of a text field (e.g. Code), to learn its limits without printing it."""
    lens = [len(str(r.get(field))) for r in rows if r.get(field)]
    return {"max": max(lens), "min": min(lens)} if lens else {}


# -- time ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Block:
    record_id: str
    employee_id: str
    day: str            # YYYY-MM-DD of StartTime
    minutes: int
    cost_centre_id: str | None
    activity_id: str | None


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def blocks_from_work_records(records: list[dict], max_hours: float = 16) -> tuple[list[Block], dict]:
    """WorkRecords -> blocks. Skipped: still open (no EndTime), zero length, longer than max_hours
    (usually a missed clock-out)."""
    blocks: list[Block] = []
    skipped = {"open": 0, "zero": 0, "too_long": 0}
    for r in records:
        start, end = _ts(r.get("StartTime")), _ts(r.get("EndTime"))
        if start is None or end is None:
            skipped["open"] += 1
            continue
        minutes = r.get("DurationMins")
        if not isinstance(minutes, (int, float)) or minutes <= 0:
            minutes = (end - start).total_seconds() / 60
        if minutes <= 0:
            skipped["zero"] += 1
            continue
        if minutes > max_hours * 60:
            skipped["too_long"] += 1
            continue
        cc, act = r.get("CostCentreId"), r.get("ActivityId")
        blocks.append(Block(str(r.get("Id")), str(r.get("EmployeeId")), start.date().isoformat(), int(round(minutes)),
                            str(cc) if cc else None, str(act) if act else None))
    return blocks, skipped


# -- cost centres --------------------------------------------------------------------
def asana_gid(cost_centre: dict, field: str = "Custom1") -> str | None:
    m = LINK_RE.match(str(cost_centre.get(field) or "").strip())
    return m.group(1) if m else None


def is_part(task: dict) -> bool:
    """A build part in 3.1 Build Schedule: 'JJJJ.DDDD.<pos>.<Name>.', not a .DRAWING parent, with subtasks."""
    name = (task.get("name") or "").strip()
    if not PART_RE.match(name) or name.lower().rstrip(". ").endswith(".drawing"):
        return False
    return (task.get("num_subtasks") or 0) > 0


def is_machining_line(task: dict) -> bool:
    """'4 off 1601. 8000.A.069 - Slider Machining INHOUSE' (no subtasks; time goes on the line itself)."""
    n = (task.get("name") or "").lower()
    return "machining" in n and "inhouse" in n and bool(MACHINING_JOB_RE.search(n))


def part_code(name: str) -> str:
    """'1573.1004.B.MainStairFrame.' -> '1573.1004.B' (what a worker types to find it)."""
    m = PART_RE.match(name.strip())
    return ".".join(m.groups()) if m else name.strip()[:20]


def job_number(name: str) -> str | None:
    m = JOB_RE.match(name or "")
    return m.group(1) if m else None


def part_cost_centre(task: dict, job: str | None, link_field: str = "Custom1") -> dict:
    name = " ".join((task.get("name") or "").split())
    return {"Name": name[:100], "Code": part_code(name), link_field: f"asana:{task['gid']}",
            "Custom2": "part", "Custom3": job or ""}


def machining_cost_centre(task: dict, link_field: str = "Custom1") -> dict:
    name = " ".join((task.get("name") or "").split())
    m = MACHINING_JOB_RE.search(name)
    job = m.group(1) if m else ""
    return {"Name": name[:100], "Code": f"M{task['gid'][-6:]}", link_field: f"asana:{task['gid']}",
            "Custom2": "machining", "Custom3": job}


def site_cost_centres(plan: dict, ringfence_m: float, link_field: str = "Custom1") -> tuple[list[dict], list[str]]:
    """Service jobs from the local Jibble site plan (data/Sesame_Lift_Locations/jibble_import/jibble_plan.json,
    gitignored: it holds client addresses). One cost centre per job, geofenced on its site.
    Returns (cost centres, problems as job gids)."""
    locs = {loc["id"]: loc for loc in plan.get("locations") or []}
    out, problems = [], []
    for p in plan.get("projects") or []:
        loc = locs.get(p.get("locationId"))
        gid = str(p.get("asana_job") or "")
        if not loc or loc.get("lat") is None or not gid:
            problems.append(gid or "?")
            continue
        name = " ".join((p.get("name") or "").split())
        out.append({"Name": name[:100], "Code": job_number(name) or f"S{gid[-6:]}", link_field: f"asana:{gid}",
                    "Custom2": "site", "Latitude": float(loc["lat"]), "Longitude": float(loc["lng"]),
                    "Ringfence": ringfence_m})
    # Several lifts on one site can share a job number (e.g. 4 jobs numbered 1524). Make each code unique
    # with the end of its Asana gid, which never changes, so codes stay put when jobs are added.
    seen: dict[str, int] = {}
    for cc in out:
        seen[cc["Code"]] = seen.get(cc["Code"], 0) + 1
    for cc in out:
        if seen[cc["Code"]] > 1:
            cc["Code"] = f"{cc['Code']}-{cc[link_field].rsplit(':', 1)[-1][-3:]}"
    return out, problems


COMPARED = ("Name", "Code", "Latitude", "Longitude", "Ringfence", "Custom2", "Custom3")


def _differs(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) > 1e-6
    return (a if a not in (None, "") else None) != (b if b not in (None, "") else None)


def diff_cost_centres(existing: list[dict], desired: list[dict], *, link_field: str = "Custom1",
                      archive_kinds: tuple[str, ...] = ()) -> tuple[list[dict], list[dict], list[dict]]:
    """Plan (creates, updates, archives). Only cost centres carrying an 'asana:' link are ever changed;
    anything set up by hand in Chronicle is left alone. Archive (never delete) applies only to linked
    cost centres of the given kinds (Custom2) that are no longer wanted."""
    have = {asana_gid(c, link_field): c for c in existing if asana_gid(c, link_field)}
    creates, updates, archives = [], [], []
    wanted = set()
    for d in desired:
        gid = asana_gid(d, link_field)
        wanted.add(gid)
        cur = have.get(gid)
        if cur is None:
            creates.append({**d, "Archived": False})
            continue
        if cur.get("Archived") or any(k in d and _differs(cur.get(k), d[k]) for k in COMPARED):
            updates.append({**cur, **d, "Archived": False})
    for gid, cur in have.items():
        if gid not in wanted and not cur.get("Archived") and cur.get("Custom2") in archive_kinds:
            archives.append({**cur, "Archived": True})
    return creates, updates, archives


def diff_activities(existing: list[dict], desired: list[dict]) -> list[dict]:
    """Activities to create (matched by name, ignoring case and spacing). Never renamed or deleted."""
    have = {" ".join((a.get("Name") or "").lower().split()) for a in existing}
    return [{**d, "Archived": False} for d in desired if " ".join(d["Name"].lower().split()) not in have]


# -- block -> Asana task ---------------------------------------------------------------
def resolve_block(block: Block, cost_centres: dict[str, dict], activities: dict[str, dict],
                  parts: dict[str, dict], worker_gid: str | None, link_field: str = "Custom1") -> tuple[str | None, str]:
    """Which Asana task a block belongs to, and how it was decided.

    parts: {part gid: part task with '_subtasks'} for linked build parts.
    """
    cc = cost_centres.get(block.cost_centre_id or "")
    if cc is None:
        return None, "no-cost-centre"
    gid = asana_gid(cc, link_field)
    if not gid:
        return None, "cost-centre-not-linked"
    part = parts.get(gid)
    if part is None:
        return gid, "linked-task"  # a service job or machining line: time goes on the task itself
    act = (activities.get(block.activity_id or "") or {}).get("Name") or ""
    canon = canonical_activity(act) if act else None
    sub = choose_subtask(canon, part.get("_subtasks") or [], part.get("name") or "", worker_gid) if canon else None
    return ((sub or part)["gid"], "subtask" if sub else "part-no-matching-subtask")
