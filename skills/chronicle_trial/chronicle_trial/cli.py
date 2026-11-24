"""Command line: python -m chronicle_trial <check|probe|setup|timesheet> ...

Local runs only (no GitHub Actions): the repository is public and Chronicle allows only
10 requests per endpoint every 10 minutes. Console output carries counts, codes and IDs only;
anything with names or emails is written to files under local/ (gitignored).

Secrets come from Doppler, or from the environment if already set:
  CHRONICLE_CLIENT_ID, CHRONICLE_CLIENT_SECRET   issued by Chronicle (openclaw/prd)
  ASANA_SERVICE_KEY                              optional, read-only use here (vps_hermes/prd);
                                                 ASANA_TOKEN in the environment overrides it
Nothing in this tool writes to Asana.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from .client import Chronicle, RateLimiter
from .model import (asana_gid, blocks_from_work_records, diff_activities, diff_cost_centres, is_machining_line,
                    is_part, job_number, machining_cost_centre, part_cost_centre, resolve_block, shape,
                    site_cost_centres, text_lengths)
from .shared import Asana, HttpError, doppler_cli, load_doppler, safe_err

HERE = Path(__file__).resolve().parent.parent
REPO = HERE.parents[1]
LOCAL = HERE / "local"

DOPPLER_SOURCES = (
    {"project": "openclaw", "config": "prd", "token_env": "DOPPLER_TOKEN_OPENCLAW",
     "names": ("CHRONICLE_CLIENT_ID", "CHRONICLE_CLIENT_SECRET")},
    {"project": "vps_hermes", "config": "prd", "token_env": "DOPPLER_TOKEN_VPS_HERMES",
     "names": ("ASANA_SERVICE_KEY",)},
)
PART_FIELDS = "name,num_subtasks,completed,custom_fields.gid,custom_fields.display_value"
SUB_FIELDS = "name,completed,assignee.gid"


def _env(*names: str) -> str | None:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v.strip().strip('"')
    return None


def load_config(path: str | None) -> dict:
    return json.loads(Path(path or HERE / "config.json").read_text(encoding="utf-8"))


def make_client(cfg: dict, *, dry_run: bool, log, max_wait: float | None = None) -> Chronicle | None:
    cid, secret = _env("CHRONICLE_CLIENT_ID"), _env("CHRONICLE_CLIENT_SECRET")
    if not (cid and secret):
        return None
    api = cfg["api"]
    rl = api.get("rate_limit") or {}
    limiter = RateLimiter(rl.get("requests", 10), rl.get("per_seconds", 600), max_wait=max_wait, log=log)
    return Chronicle(cid, secret, dry_run=dry_run, log=log, base=api["base"], token_url=api.get("token_url"),
                     scope=api.get("scope"), limiter=limiter, page_size=api.get("page_size", 500))


def make_asana(log) -> Asana | None:
    token = _env("ASANA_TOKEN", "ASANA_SERVICE_KEY")
    # Always dry-run: this tool only reads Asana.
    return Asana(token, dry_run=True, log=log) if token else None


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M")


def _pattern(value) -> str:
    """'2026-11-24T08:00:00' -> '9999-99-99T99:99:99': the format of a value without the value."""
    return "".join("9" if ch.isdigit() else ("A" if ch.isalpha() else ch) for ch in str(value))[:40]


# -- check ----------------------------------------------------------------------------
def cmd_check(c: Chronicle, log) -> int:
    types = c.absence_types()
    people = c.employees()
    log(f"Chronicle OK (token sent as {c.auth_mode}): {len(types)} absence types, {len(people)} employees")
    return 0


# -- probe ----------------------------------------------------------------------------
def cmd_probe(c: Chronicle, cfg: dict, asana: Asana | None, out_dir: Path, log) -> int:
    today = date.today()
    d0, d1 = (today - timedelta(days=14)).isoformat(), today.isoformat()
    reads = [
        ("AbsenceTypes", c.absence_types),
        ("Employees", c.employees),
        ("Leavers", c.leavers),
        ("Activities", c.activities),
        ("CostCentres", c.cost_centres),
        ("Absences", c.absences),
        ("AbsenteeRecords", c.absentee_records),
        ("Breaks", c.breaks),
        ("Shifts", c.shifts),
        ("ShiftBreaks", lambda: c.get_all("/api/ShiftBreaks")),
        ("WorkRecords", lambda: c.work_records(d0, d1)),
        ("ScheduledShifts", lambda: c.scheduled_shifts(d0, (today + timedelta(days=14)).isoformat())),
        ("DailyOvertime", lambda: c.get_all("/api/DailyOvertime", {"startDate": d0, "endDate": d1})),
        ("WeeklyOvertime", lambda: c.get_all("/api/WeeklyOvertime", {"startDate": d0, "endDate": d1})),
    ]
    report: dict = {"taken_at": datetime.now().isoformat(timespec="seconds"), "window": [d0, d1],
                    "page_size": c.page_size, "endpoints": {}, "notes": []}
    data: dict[str, list] = {}
    for name, fn in reads:
        try:
            rows = fn()
            data[name] = rows
            report["endpoints"][name] = shape(rows)
            log(f"{name}: {len(rows)} rows, {len(report['endpoints'][name]['fields'])} fields")
        except Exception as e:
            report["endpoints"][name] = {"error": safe_err(e)}
            log(f"{name}: FAILED {safe_err(e)}")

    # Raw clockings have no date filter; learn whether orderBy is understood.
    clock_rows: list[dict] | None = None
    order_note = "ClockingTime desc accepted"
    try:
        clock_rows = c.real_clockings(take=200)
    except HttpError as e:
        order_note = f"rejected ({safe_err(e)})"
        try:
            clock_rows = c.real_clockings(take=200, order_by=None)
        except Exception as e2:
            report["endpoints"]["RealClockings"] = {"error": safe_err(e2)}
    if clock_rows is not None:
        report["endpoints"]["RealClockings"] = {**shape(clock_rows), "orderBy": order_note}
        report["notes"].append(f"RealClockings with GPS: {sum(1 for r in clock_rows if r.get('Latitude'))} of {len(clock_rows)}")
        report["notes"].append(f"RealClockings with CostCentreId: {sum(1 for r in clock_rows if r.get('CostCentreId'))}")
        log(f"RealClockings: {len(clock_rows)} rows; orderBy {order_note}")
    else:
        log(f"RealClockings: FAILED {report['endpoints']['RealClockings']['error']}")

    # Facts the trial needs, as counts and formats only.
    wr = data.get("WorkRecords") or []
    if wr:
        report["notes"].append(f"WorkRecords StartTime format: {_pattern(wr[0].get('StartTime'))}")
        report["notes"].append(f"WorkRecords with CostCentreId: {sum(1 for r in wr if r.get('CostCentreId'))} of {len(wr)}; "
                               f"with ActivityId: {sum(1 for r in wr if r.get('ActivityId'))}")
    for name in ("Activities", "CostCentres"):
        if data.get(name):
            report["notes"].append(f"{name} Code length: {text_lengths(data[name], 'Code')}")
    emps = data.get("Employees") or []
    emails = {(e.get("Email") or e.get("Email2") or "").strip().lower() for e in emps} - {""}
    report["notes"].append(f"Employees with an email: {len(emails)} of {len(emps)}")
    if asana and emails:
        try:
            users = asana.users_by_email(cfg["asana"]["workspace"])
            report["notes"].append(f"Employee emails that match an Asana user: {len(emails & set(users))} of {len(emails)}")
        except Exception as e:
            report["notes"].append(f"Asana users unavailable: {safe_err(e)}")
    report["token_sent_as"] = c.auth_mode
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"probe_{_stamp()}.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for n in report["notes"]:
        log(f"- {n}")
    log(f"Probe report (no names or values): {path}")
    return 0


# -- setup ----------------------------------------------------------------------------
def _part_job(task: dict, field_gid: str) -> str | None:
    for f in task.get("custom_fields") or []:
        if f.get("gid") == field_gid and job_number(f.get("display_value") or ""):
            return job_number(f["display_value"])
    return job_number(task.get("name") or "")


def load_parts(asana: Asana, cfg: dict, source: str, machining: bool, log) -> tuple[list[dict], list[str]]:
    """Build parts (and optionally machining lines) as desired cost centres. Returns (cost centres, problems)."""
    a = cfg["asana"]
    link = cfg.get("link_field", "Custom1")
    out, problems = [], []
    if source == "monitored":
        tasks = []
        for gid in a.get("monitored_parts", []):
            try:
                t = asana.task(gid, PART_FIELDS)
                t["gid"] = gid
                tasks.append(t)
            except Exception as e:
                problems.append(f"part {gid}: {safe_err(e)}")
        tasks = [t for t in tasks if not t.get("completed")]
        parts = [t for t in tasks if is_part(t) or t.get("num_subtasks")]
        lines = []
    else:
        tasks = asana._pages(f"/projects/{a['build_schedule_project']}/tasks",
                             {"completed_since": "now", "opt_fields": PART_FIELDS})
        parts = [t for t in tasks if is_part(t)]
        lines = [t for t in tasks if is_machining_line(t)] if machining else []
    for t in parts:
        out.append(part_cost_centre(t, _part_job(t, a["project_name_field"]), link))
    for t in lines:
        out.append(machining_cost_centre(t, link))
    log(f"Asana: {len(parts)} part(s){f', {len(lines)} machining line(s)' if machining else ''} from {source}")
    return out, problems


def cmd_setup(c: Chronicle, cfg: dict, asana: Asana | None, args, log) -> int:
    link = cfg.get("link_field", "Custom1")
    desired: list[dict] = []
    problems: list[str] = []
    if args.sites:
        plan_path = Path(args.sites)
        if not plan_path.is_absolute():
            plan_path = REPO / plan_path
        if not plan_path.exists():
            log(f"Site plan not found: {plan_path} (pass --sites <path to jibble_plan.json> or --sites '')")
            return 2
        sites, bad = site_cost_centres(json.loads(plan_path.read_text(encoding="utf-8")),
                                       float(cfg["sites"]["ringfence_m"]), link)
        desired += sites
        problems += [f"site job {g}: no location or coordinates" for g in bad]
        log(f"Sites: {len(sites)} service job(s) with a geofence of {cfg['sites']['ringfence_m']}")
    if args.parts != "none":
        if not asana:
            log("Parts skipped: no Asana token (ASANA_SERVICE_KEY or ASANA_TOKEN)")
        else:
            parts, bad = load_parts(asana, cfg, args.parts, args.machining, log)
            desired += parts
            problems += bad

    existing_cc = c.cost_centres()
    existing_act = c.activities()
    archive_kinds = ("part", "machining") if args.archive else ()
    creates, updates, archives = diff_cost_centres(existing_cc, desired, link_field=link, archive_kinds=archive_kinds)
    act_creates = diff_activities(existing_act, cfg.get("activities") or [])
    if args.limit is not None:
        creates = creates[:args.limit]
    log(f"Chronicle now: {len(existing_cc)} cost centre(s), {len(existing_act)} activit(ies)")
    log(f"Plan: activities +{len(act_creates)}; cost centres +{len(creates)}, ~{len(updates)} updated, "
        f"{len(archives)} archived")
    for kind, rows in (("create", creates), ("update", updates), ("archive", archives)):
        if rows:
            log(f"  {kind}: " + ", ".join(sorted(str(r.get("Code")) for r in rows)))
    if act_creates:
        log("  activities: " + ", ".join(a["Code"] for a in act_creates))
    calls = len(act_creates) + len(creates) + len(updates) + len(archives)
    if calls > 10:
        log(f"  {calls} writes at 10 per endpoint per 10 minutes: allow about {((calls // 10) + 1) * 10} minutes")
    for p in problems:
        log(f"  problem: {p}")

    errors = 0
    for body in act_creates:
        errors += _try(lambda: c.create_activity(body), f"activity {body.get('Code')}", log)
    for body in creates:
        errors += _try(lambda: c.create_cost_centre(body), f"cost centre {body.get('Code')}", log)
    for body in updates + archives:
        errors += _try(lambda: c.update_cost_centre(body), f"cost centre {body.get('Code')}", log)
    if not c.dry_run:
        log(f"Done: {calls - errors} write(s) sent, {errors} failed")
    else:
        log("Dry run: nothing sent. Add --apply to write.")
    return 1 if errors else 0


def _try(fn, what: str, log) -> int:
    try:
        fn()
        return 0
    except Exception as e:
        log(f"  failed: {what}: {safe_err(e)}")
        return 1


# -- timesheet ------------------------------------------------------------------------
def cmd_timesheet(c: Chronicle, cfg: dict, asana: Asana | None, d0: str, d1: str, out: Path, log) -> int:
    link = cfg.get("link_field", "Custom1")
    records = c.work_records(d0, d1)
    emps = {str(e.get("Id")): (e.get("Email") or e.get("Email2") or "").strip().lower() for e in c.employees()}
    acts = {str(a.get("Id")): a for a in c.activities()}
    ccs = {str(cc.get("Id")): cc for cc in c.cost_centres()}
    blocks, skipped = blocks_from_work_records(records, cfg.get("max_block_hours", 16))

    users: dict[str, str] = {}
    parts: dict[str, dict] = {}
    if asana:
        try:
            users = asana.users_by_email(cfg["asana"]["workspace"])
            used = {str(b.cost_centre_id) for b in blocks}
            part_gids = {asana_gid(cc, link) for i, cc in ccs.items()
                         if i in used and cc.get("Custom2") == "part" and asana_gid(cc, link)}
            for gid in sorted(part_gids):
                t = asana.task(gid, "name")
                t["gid"] = gid
                t["_subtasks"] = asana.subtasks(gid, SUB_FIELDS)
                parts[gid] = t
        except Exception as e:
            log(f"Asana unavailable ({safe_err(e)}): blocks resolved to cost centre links only")

    how = Counter()
    minutes = Counter()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["day", "employee_id", "email", "asana_user", "cost_centre_code", "activity", "minutes",
                    "asana_task", "how", "work_record_id"])
        for b in sorted(blocks, key=lambda b: (b.day, b.employee_id)):
            email = emps.get(b.employee_id, "")
            worker = users.get(email)
            task, why = resolve_block(b, ccs, acts, parts, worker, link)
            if not email:
                why += "; employee has no email"
            elif asana and not worker:
                why += "; no Asana user for email"
            how[why] += 1
            minutes["mapped" if task else "unmapped"] += b.minutes
            w.writerow([b.day, b.employee_id, email, worker or "", (ccs.get(b.cost_centre_id or "") or {}).get("Code", ""),
                        (acts.get(b.activity_id or "") or {}).get("Name", ""), b.minutes, task or "", why, b.record_id])
    log(f"WorkRecords {d0}..{d1}: {len(records)} records, {len(blocks)} blocks "
        f"(skipped: {', '.join(f'{k} {v}' for k, v in skipped.items())})")
    for k, v in how.most_common():
        log(f"  {k}: {v}")
    log(f"Minutes mapped to an Asana task: {minutes['mapped']}; not mapped: {minutes['unmapped']}")
    log(f"Timesheet (has emails; keep local): {out}")
    return 0


# -- main -----------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="chronicle_trial")
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="read-only: token works, two small reads")
    p = sub.add_parser("probe", help="read-only: shape of every endpoint, written to local/")
    p.add_argument("--out", default=str(LOCAL))
    s = sub.add_parser("setup", help="activities and cost centres (dry run unless --apply)")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--archive", action="store_true", help="archive linked parts/machining lines no longer wanted")
    s.add_argument("--sites", default=None, help="jibble_plan.json with service sites ('' to skip)")
    s.add_argument("--parts", choices=["monitored", "discover", "none"], default="monitored")
    s.add_argument("--machining", action="store_true", help="with --parts discover: one cost centre per machining line")
    s.add_argument("--limit", type=int, help="create at most N cost centres this run")
    t = sub.add_parser("timesheet", help="read-only: WorkRecords mapped to Asana tasks, as a local CSV")
    t.add_argument("--from", dest="d0", default=(date.today() - timedelta(days=7)).isoformat())
    t.add_argument("--to", dest="d1", default=date.today().isoformat())
    t.add_argument("--out", default=None)
    t.add_argument("--no-asana", action="store_true")
    args = ap.parse_args(argv)

    log = lambda msg: print(msg, flush=True)  # noqa: E731
    try:
        n = load_doppler(cli=doppler_cli(), sources=DOPPLER_SOURCES)
        if n:
            log(f"Loaded {n} secret(s) from Doppler")
    except Exception as e:  # never print the response: it would hold the secrets
        log(f"Doppler unavailable ({safe_err(e)}); using the environment only")
    cfg = load_config(args.config)
    if args.cmd == "setup" and args.sites is None:
        args.sites = cfg["sites"]["plan_file"]
    dry = not getattr(args, "apply", False)
    c = make_client(cfg, dry_run=dry, log=log)
    if c is None:
        log("Chronicle key not configured: add CHRONICLE_CLIENT_ID and CHRONICLE_CLIENT_SECRET to Doppler openclaw/prd.")
        return 2
    asana = None if getattr(args, "no_asana", False) else make_asana(log)
    try:
        if args.cmd == "check":
            return cmd_check(c, log)
        if args.cmd == "probe":
            return cmd_probe(c, cfg, asana, Path(args.out), log)
        if args.cmd == "setup":
            return cmd_setup(c, cfg, asana, args, log)
        out = Path(args.out) if args.out else LOCAL / f"timesheet_{args.d0}_{args.d1}.csv"
        return cmd_timesheet(c, cfg, asana, args.d0, args.d1, out, log)
    except HttpError as e:
        log(f"Chronicle call failed: {safe_err(e)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
