# Chronicle Online: API review and trial plan (reference)

Written 24 Nov 2026, while waiting for Chronicle to issue an API client ID and secret. Chronicle Online
(Chronicle Computing Ltd, UK) is being trialled as an alternative to Jibble for time and attendance with
geofencing. This file records what the API can and cannot do, how it maps onto our Asana model, what is
already built, and how the trial runs, so none of it has to be rediscovered.

- Swagger: https://chronicleonlineapi.azurewebsites.net/swagger/ui/index (spec: `/swagger/docs/v1`, Swagger 2.0)
- Vendor API pages: https://www.chronicle-online.co.uk/api/ and https://www.chronicle-online.co.uk/new-chronicle-api/
- Jibble equivalent: `skills/jibble_sync` (`SKILL.md`, `TASK_MAPPING.md`)

## 1. What the API offers (read from the spec, 24 Nov)

| Area | Endpoint | Read | Write | Notes |
| --- | --- | --- | --- | --- |
| People | `Employees` | yes | POST, PUT | Email, Email2, BadgeId, PayRollNo, ManagerId, Custom1-10, TimeZone. No delete; leavers via `Leavers` (read). Holds sensitive HR fields (NI number, date of birth, religion, next of kin): never logged. |
| Sites / jobs | `CostCentres` | yes | POST, PUT, DELETE | **Latitude, Longitude, Ringfence (geofence radius)**, Code, Name, Custom1-5, Archived, OutOfBounds, RosterId, CostCentreGroupId. |
| Labour types | `Activities` | yes | POST, PUT, DELETE | Name, Code, Archived, IsBreak, IsJobAndFinish, Offsite. |
| Time | `WorkRecords` | yes (employeeId, startDate, endDate) | no | Already paired blocks: StartTime, EndTime, DurationMins, **CostCentreId, ActivityId**, IsContracted. |
| Raw clocks | `RealClockings` | yes (orderBy, skip, take only: **no date filter**) | no | ClockingTime, ClockingType, **Latitude, Longitude**, CostCentreId, ClockingDevice. |
| Holiday types | `Absences`, `AbsenceTypes` | yes | Absences: POST, PUT | AbsenceTypeId: Holiday 1, Sickness 2, Absence 3. |
| Holiday bookings | `AbsenteeRecords` | yes | POST, DELETE (**no PUT**) | Status: Authorised 0, Requested 10, Declined 20. |
| Rota | `Shifts`, `ShiftBreaks`, `Breaks` | yes | POST, PUT, DELETE | Shifts carry auto clock-in/out rules (`AUT_ClockIn_*`, `AUT_ClockOut_*`, `AutoClockOutAfter`). |
| Planned work | `ScheduledShifts` | yes (startDate, endDate required) | POST, DELETE | EmployeeId, ShiftDate, ShiftId, **CostCentreId**: a planned visit can be put on a person's day at a site. |
| Overtime | `DailyOvertime`, `WeeklyOvertime` | yes | no | |

Not in the API: locations separate from cost centres, cost centre groups, rosters, terminals, users,
projects or tasks under a cost centre, webhooks, change feeds (no `modified since` filter).

**Auth.** OAuth2 client credentials. Chronicle issues a client ID and secret by hand. The swagger's token URL
(`https://localhost:44333/token`) is a placeholder. The real one is `https://chronicleonlineapi.azurewebsites.net/token`:
with no credentials it answers `400 {"error":"invalid_client"}`, so it exists. Every `/api/*` call without a token
answers `401` with `WWW-Authenticate: Bearer`. Tokens last 20 minutes. The swagger names a scope `api1`.

**Rate limit:** "Each endpoint allows a maximum of 10 requests every 10 minutes" (vendor API page). This shapes
everything:
- A 15-minute sync is fine: about 4 reads per run, each to a different endpoint.
- Creating sites is slow. 37 site cost centres take about 40 minutes and 120 cost centres about 2 hours; the
  client waits by itself.
- There is no bulk create.

## 2. Chronicle against Jibble

| Need | Jibble (in trial) | Chronicle (from docs and the 24 Nov call) |
| --- | --- | --- |
| Geofence | Per location; 50 m stored, but reminders and automation need 300 m or more | Per cost centre (`Ringfence`); vendor says it can go down to 1 m. Units to confirm. |
| Automatic clock-in on arrival | Yes, but those entries carry no project or activity | **No**: the worker opens the app and clocks in (confirmed on the call) |
| What the worker picks | Project (under a client) + activity | Cost centre + activity |
| Site and job in one | No: a location and a project are separate | Yes: the cost centre is both |
| Time out of the API | Raw in/out events; the sync pairs them | **Pre-paired WorkRecords** with duration, cost centre and activity |
| GPS on clock events | Yes | Yes (`RealClockings`), but no date filter |
| Holiday approve or decline from Asana | Yes (PATCH status) | Not directly: no PUT on AbsenteeRecords; would need delete and re-create (to test) |
| Plan a visit on a person's day | No | Yes: `ScheduledShifts` with a cost centre |
| API limits | Pending from Jibble | 10 requests per endpoint per 10 minutes |
| Webhooks | On request | None mentioned |
| Facial recognition | n/a | In the phone app (vendor FAQ) |
| Accounts link | n/a | Xero, IRIS, Staffology and others listed; **Sage not listed** |

Neither tool has tasks under a project. In both, the sync picks the Asana subtask from the activity.

## 3. How Chronicle maps onto Asana (built)

| Chronicle | Holds | Asana |
| --- | --- | --- |
| Cost centre, `Custom2 = site` | Service job, geofenced on the lift's site (from the local Jibble site plan) | 4.0 Service Schedule job task |
| Cost centre, `Custom2 = part` | One build part, no geofence | Part task; time goes to the subtask chosen by activity (same rules as Jibble) |
| Cost centre, `Custom2 = machining` (optional) | One in-house machining line | The line task itself |
| Cost centre made by hand (e.g. Workshop, `0006`) | General work | Not linked: reported, not mapped (see `skills/jibble_sync/TASK_MAPPING.md` 4.3) |
| Activity | Labour type (Weld, Assembly, QC, ...) | Subtask name prefix |
| Employee `Email` | Person | Asana user with the same email |

- **The link to Asana** is `Custom1 = asana:<task gid>` on the cost centre. It survives renames and is never
  guessed from a name. Cost centres without it, such as ones made by hand, are never changed by the tool.
- **Codes are what a worker types:**
  - a job number for a site (`1087`). Where several lifts share one number, the end of the gid is added
    (`1524-056`); on 24 Nov this applied to 4 jobs numbered 1524 and 2 numbered 1508;
  - a part code for a part (`1573.1004.B`);
  - `M` plus the last 6 digits of the gid for a machining line.
- **Job numbers differ** between build and service (see `skills/jibble_sync/TASK_MAPPING.md` section 1).

## 4. What is built (`python -m chronicle_trial ...`, run from `skills/chronicle_trial`)

| Command | Does | Writes |
| --- | --- | --- |
| `check` | Gets a token and makes two small reads | Nothing |
| `probe` | Reads every endpoint once and writes `local/probe_<time>.json`. The report has row counts, how full each field is, value counts for enum and flag fields only, the date format, Code lengths, whether `orderBy` works, and how many employee emails match Asana users | Local file only |
| `setup` | Plans activities and cost centres (sites from the plan file; parts from `monitored_parts`, or `--parts discover` for every open part in 3.1 Build Schedule; `--machining` adds machining lines). Dry run unless `--apply`; `--archive` archives linked parts that are no longer open; `--limit N` caps creates | Chronicle, only with `--apply` |
| `timesheet --from --to` | WorkRecords mapped to Asana tasks, written as `local/timesheet_*.csv`, with counts printed | Local file only |

- Nothing writes to Asana. Writing time into Asana comes after the trial data is trusted (section 6, step 5).
- Secrets come from Doppler `openclaw/prd`: `CHRONICLE_CLIENT_ID`, `CHRONICLE_CLIENT_SECRET`. The Asana read
  uses `ASANA_SERVICE_KEY` (vps_hermes/prd), or `ASANA_TOKEN` in the environment.
- Runs are local only. There is no GitHub Actions workflow, because the repo is public and the rate limit is tight.
- Console output has counts, codes and IDs. Anything with emails stays in `local/`, which is gitignored.
- The HTTP helper, Doppler loader, Asana client and activity matcher are reused from `skills/jibble_sync`.
- Tests: `python -m pytest tests` (offline, no keys).

## 5. The first hour after the key arrives

1. Put the ID and secret into Doppler `openclaw/prd` as `CHRONICLE_CLIENT_ID` / `CHRONICLE_CLIENT_SECRET`.
2. Run `python -m chronicle_trial check`. If the token is refused in the form body, the client retries with HTTP
   Basic by itself. If it is still refused, set `api.scope` to `api1` in `config.json`.
3. Run `python -m chronicle_trial probe`, then read the report for the open points in section 7: date format,
   page cap, whether `orderBy` works, Code length, and how many emails match.
4. Set up the Workshop cost centre (`0006`, geofenced on the workshop) by hand in the Chronicle screen. Its address
   stays out of this repo.
5. Run `python -m chronicle_trial setup --sites <path to jibble_plan.json>` (dry run), check the plan, then
   repeat with `--apply --limit 3` and open those 3 in Chronicle to check:
   - Ringfence units;
   - the map pin;
   - that they can be found in the phone app.
6. Run `setup --apply` for the rest. It takes about 40 minutes for 37 sites plus 11 parts, so leave it running.

## 6. Trial process (about 2 weeks; review call with Chronicle after)

| Step | When | What | Pass if |
| --- | --- | --- | --- |
| 1. Key and probe | Day 0 | Section 5 steps 1 to 3 | Token works; every endpoint reads; emails match Asana for the pilot people |
| 2. Setup | Day 1 | Activities, Workshop, 37 site jobs, 11 monitored parts | All visible in the app and searchable by code; geofence circles in the right place |
| 3. Pilot | Days 2-10 | 4 people: 1 workshop, 2 service engineers, 1 installer. They clock in Chronicle first and keep Jibble running as today for comparison | Daily: clock-in under 30 s; the person is inside the site geofence on at least 90% of site clock-ins |
| 4. Daily check | Days 2-10 | `timesheet` for the day before, compared with Jibble's `report manufacturing` and with TeamUp visits | At least 90% of minutes map to an Asana task; gaps explained |
| 5. Asana write test | Week 2 | Change `jibble_sync` so it takes blocks from a source adapter, then point it at Chronicle WorkRecords for the pilot people only, in dry run first | Same Asana entries as the CSV; no duplicates against Jibble-synced time |
| 6. Holiday test | Week 2 | Request a day off in the app, read it through the API, then try to approve it via the API (delete the Requested record and re-create it as Authorised) | Approval works and the person is notified, or the gap is accepted |
| 7. Planned visit test | Week 2 | Post one TeamUp visit as a `ScheduledShift` at the site cost centre | It shows on the engineer's app for that day |
| 8. Decision | End of week 2 | Score sheet below; review call with Chronicle | |

**Score sheet (1-5 each):**
- App: clock-in friction, picking a cost centre from a long list.
- Geofence accuracy in central London, where sites overlap.
- Share of time that maps to an Asana task without a person fixing it.
- API reliability within the rate limit.
- Holiday flow.
- Support responsiveness.
- Total yearly cost against Jibble.

**Stop early if any of these happen:**
- The phone app cannot pick a cost centre at clock-in.
- Geofences cannot be set per cost centre.
- WorkRecords do not carry the cost centre and activity.

## 7. Questions for Chronicle (ask with the key)

1. Token: confirm `https://chronicleonlineapi.azurewebsites.net/token`. Is the client sent in the body or as Basic?
   Is the `api1` scope needed?
2. Paging: the largest `take`, and the default when it is left out. `orderBy` and `searchQuery` syntax (for example
   `ClockingTime desc`).
3. Formats for `startDate` and `endDate`, and the time zone of StartTime and ClockingTime (UK local or UTC).
4. `Ringfence` units (metres?) and the smallest value the phone app enforces. Does the geofence block a clock-in
   outside it, or only flag it (`OutOfBounds`)?
5. Phone app:
   - Can a worker pick the cost centre and activity at clock-in, and search a list of about 120?
   - Can a cost centre be shown only to some employees or rosters?
6. What a POST returns (the new Id?), and how long `Code` and `Name` may be.
7. AbsenteeRecords have no PUT: how should an integration approve or decline a request?
8. Webhooks, or an `UpdatedDate` filter, so a sync need not re-read everything.
9. Rate limit: can it be raised for an integration (10 per 10 minutes per endpoint is tight for set-up)?
10. Is there a sandbox separate from live data?
11. Data hosting (UK or EU Azure region), a GDPR data processing agreement, and how a trial converts to live.
12. Sage: any export or integration (not listed alongside Xero, IRIS and Staffology)?
13. Offline clocking in the phone app (the tablet app says "coming soon").
