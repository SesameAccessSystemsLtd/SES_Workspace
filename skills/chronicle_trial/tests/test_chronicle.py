"""Offline tests: no network, no keys. Run from skills/chronicle_trial: python -m pytest tests"""
import json

import pytest

from chronicle_trial import cli
from chronicle_trial.client import Chronicle, RateLimited, RateLimiter, endpoint_of
from chronicle_trial.model import (Block, asana_gid, blocks_from_work_records, diff_activities, diff_cost_centres,
                                   is_machining_line, is_part, machining_cost_centre, part_code, part_cost_centre,
                                   resolve_block, shape, site_cost_centres)
from chronicle_trial.shared import HttpError


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeHttp:
    """Answers by (method, url-path); records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, **kw):
        path = url.split("chronicleonlineapi.azurewebsites.net", 1)[-1]
        self.calls.append((method, path, kw))
        r = self.routes[(method, path)]
        if callable(r):
            r = r(kw)
        if isinstance(r, Exception):
            raise r
        return r


def token_ok(kw):
    return {"access_token": "t", "expires_in": 1200}


def client(routes, clock=None, **kw):
    clock = clock or FakeClock()
    http = FakeHttp(routes)
    lim = RateLimiter(10, 600, clock=clock, sleep=clock.sleep)
    return Chronicle("id", "secret", http=http, limiter=lim, clock=clock, **kw), http, clock


# -- client --------------------------------------------------------------------------
def test_endpoint_of():
    assert endpoint_of("/api/CostCentres/12") == "/api/CostCentres"
    assert endpoint_of("/api/WorkRecords?x=1") == "/api/WorkRecords"
    assert endpoint_of("/token") == "/token"


def test_token_in_body_then_reused():
    c, http, _ = client({("POST", "/token"): token_ok, ("GET", "/api/AbsenceTypes"): [{"Id": 1}]})
    c.absence_types()
    c.absence_types()
    assert [m for m, p, _ in http.calls].count("POST") == 1
    assert http.calls[0][2]["form"]["client_id"] == "id"
    assert c.auth_mode == "body"
    assert http.calls[1][2]["headers"]["Authorization"] == "Bearer t"


def test_token_falls_back_to_basic():
    def tok(kw):
        if "client_id" in kw["form"]:
            return HttpError(400, '{"error":"invalid_client"}', "POST", "https://x/token")
        assert kw["headers"]["Authorization"].startswith("Basic ")
        return {"access_token": "b", "expires_in": 1200}
    c, http, _ = client({("POST", "/token"): tok, ("GET", "/api/AbsenceTypes"): []})
    c.absence_types()
    assert c.auth_mode == "basic"


def test_token_refreshed_when_expired_and_on_401():
    state = {"n": 0}

    def types(kw):
        state["n"] += 1
        return HttpError(401, "", "GET", "https://x/api/AbsenceTypes") if state["n"] == 2 else []
    c, http, clock = client({("POST", "/token"): token_ok, ("GET", "/api/AbsenceTypes"): types})
    c.absence_types()
    c.absence_types()  # 401 -> new token -> retry
    assert [m for m, p, _ in http.calls].count("POST") == 2
    clock.t += 1200
    c.absence_types()
    assert [m for m, p, _ in http.calls].count("POST") == 3


def test_rate_limiter_waits_on_eleventh_call():
    clock = FakeClock()
    lim = RateLimiter(10, 600, clock=clock, sleep=clock.sleep)
    for _ in range(10):
        lim.acquire("/api/X")
    start = clock.t
    lim.acquire("/api/X")
    assert clock.t - start >= 600
    lim.acquire("/api/Y")  # other endpoints are counted separately


def test_rate_limiter_max_wait_raises():
    clock = FakeClock()
    lim = RateLimiter(2, 600, clock=clock, sleep=clock.sleep, max_wait=10)
    lim.acquire("/api/X")
    lim.acquire("/api/X")
    with pytest.raises(RateLimited):
        lim.acquire("/api/X")


def test_paging_stops_on_odd_short_page_and_checks_round_ones():
    pages = {0: [{"Id": i} for i in range(100)], 100: []}
    c, http, _ = client({("POST", "/token"): token_ok,
                         ("GET", "/api/Employees"): lambda kw: pages[kw["params"]["skip"]]}, page_size=500)
    assert len(c.employees()) == 100  # 100 is a multiple of 50: one more page is read to be sure
    gets = [kw["params"] for m, p, kw in http.calls if m == "GET"]
    assert [g["skip"] for g in gets] == [0, 100]

    c2, http2, _ = client({("POST", "/token"): token_ok, ("GET", "/api/Employees"): [{"Id": 1}] * 7})
    assert len(c2.employees()) == 7
    assert sum(1 for m, *_ in http2.calls if m == "GET") == 1


def test_dry_run_sends_no_writes():
    logs = []
    c, http, _ = client({("POST", "/token"): token_ok}, dry_run=True, log=logs.append)
    c.create_cost_centre({"Code": "1087"})
    assert http.calls == []
    assert "create cost centre 1087" in logs[0]


# -- model ---------------------------------------------------------------------------
def test_shape_never_carries_personal_values():
    rows = [{"Forename": "Alice", "Email": "a@x.com", "NationalInsuranceNo": "QQ123456C", "Latitude": 51.5,
             "PersonTypeId": 1, "Archived": False}]
    s = shape(rows)
    text = json.dumps(s)
    for secret in ("Alice", "a@x.com", "QQ123456C", "51.5"):
        assert secret not in text
    assert s["fields"]["PersonTypeId"]["values"] == {"1": 1}
    assert s["fields"]["Email"]["filled"] == 1


def test_blocks_from_work_records():
    recs = [
        {"Id": 1, "EmployeeId": 7, "StartTime": "2026-11-24T08:00:00", "EndTime": "2026-11-24T10:30:00",
         "DurationMins": 150, "CostCentreId": 3, "ActivityId": 4},
        {"Id": 2, "EmployeeId": 7, "StartTime": "2026-11-24T11:00:00", "EndTime": None},
        {"Id": 3, "EmployeeId": 7, "StartTime": "2026-11-24T00:00:00", "EndTime": "2026-11-25T18:00:00"},
        {"Id": 4, "EmployeeId": 8, "StartTime": "2026-11-24T09:00:00", "EndTime": "2026-11-24T09:45:00"},
    ]
    blocks, skipped = blocks_from_work_records(recs)
    assert [(b.record_id, b.minutes, b.cost_centre_id) for b in blocks] == [("1", 150, "3"), ("4", 45, None)]
    assert skipped == {"open": 1, "zero": 0, "too_long": 1}


def test_part_detection_and_codes():
    assert is_part({"name": "1573.1004.B.MainStairFrame.", "num_subtasks": 4})
    assert not is_part({"name": "1573.1004.B.MainStairFrame.", "num_subtasks": 0})
    assert not is_part({"name": "1573.1004.DRAWING", "num_subtasks": 3})
    assert part_code("1573.1004.B.MainStairFrame.") == "1573.1004.B"
    assert is_machining_line({"name": "4 off 1601. 8000.A.069 - Slider Machining INHOUSE"})
    cc = machining_cost_centre({"gid": "1220514692868498", "name": "4 off 1601. 8000.A.069 - Slider Machining INHOUSE"})
    assert cc["Custom3"] == "1601" and cc["Custom1"] == "asana:1220514692868498"


def test_site_cost_centres_from_plan():
    plan = {"locations": [{"id": "L1", "lat": 51.5, "lng": -0.1}, {"id": "L2", "lat": None, "lng": None}],
            "projects": [{"name": "1087 - Langley St KPF - 1037", "locationId": "L1", "asana_job": "111"},
                         {"name": "1200 - Nowhere", "locationId": "L2", "asana_job": "222"}]}
    sites, bad = site_cost_centres(plan, 50)
    assert bad == ["222"]
    assert sites[0]["Code"] == "1087" and sites[0]["Ringfence"] == 50 and sites[0]["Custom1"] == "asana:111"


def test_site_codes_unique_when_lifts_share_a_job_number():
    plan = {"locations": [{"id": "L1", "lat": 51.5, "lng": -0.1}],
            "projects": [{"name": "1524 - House Lift 1", "locationId": "L1", "asana_job": "1206092290547056"},
                         {"name": "1524 - House Lift 2", "locationId": "L1", "asana_job": "1199608950606235"},
                         {"name": "1087 - Other", "locationId": "L1", "asana_job": "333"}]}
    sites, _ = site_cost_centres(plan, 50)
    assert [s["Code"] for s in sites] == ["1524-056", "1524-235", "1087"]


def test_diff_cost_centres_touches_only_linked_rows():
    existing = [
        {"Id": 1, "Code": "1087", "Name": "old name", "Custom1": "asana:111", "Custom2": "site", "Latitude": 51.5,
         "Longitude": -0.1, "Ringfence": 50},
        {"Id": 2, "Code": "1573.1004.B", "Name": "p", "Custom1": "asana:222", "Custom2": "part"},
        {"Id": 3, "Code": "WS", "Name": "Workshop", "Custom1": None},
    ]
    desired = [
        {"Code": "1087", "Name": "1087 - Langley", "Custom1": "asana:111", "Custom2": "site", "Latitude": 51.5,
         "Longitude": -0.1, "Ringfence": 50},
        {"Code": "1588.1001.A", "Name": "new", "Custom1": "asana:333", "Custom2": "part"},
    ]
    creates, updates, archives = diff_cost_centres(existing, desired)
    assert [c["Code"] for c in creates] == ["1588.1001.A"]
    assert [(u["Id"], u["Name"]) for u in updates] == [(1, "1087 - Langley")]
    assert archives == []
    _, _, archives = diff_cost_centres(existing, desired, archive_kinds=("part",))
    assert [(a["Id"], a["Archived"]) for a in archives] == [(2, True)]


def test_diff_activities_by_name():
    new = diff_activities([{"Name": " welding /  fabrication "}], [{"Name": "Welding / Fabrication", "Code": "WELD"},
                                                                    {"Name": "Uni Work", "Code": "UNI"}])
    assert [a["Code"] for a in new] == ["UNI"]


def test_resolve_block_to_subtask_part_and_job():
    ccs = {"3": {"Custom1": "asana:500", "Custom2": "part"}, "4": {"Custom1": "asana:900", "Custom2": "site"},
           "5": {"Custom1": None}}
    acts = {"10": {"Name": "Welding / Fabrication"}, "11": {"Name": "Machining"}}
    parts = {"500": {"gid": "500", "name": "1573.1004.B.MainStairFrame.",
                     "_subtasks": [{"gid": "501", "name": "Weld - 1573.1004.B.MainStairFrame."},
                                   {"gid": "502", "name": "QC - 1573.1004.B.MainStairFrame."}]}}
    b = lambda cc, act: Block("r", "e", "2026-11-24", 60, cc, act)  # noqa: E731
    assert resolve_block(b("3", "10"), ccs, acts, parts, None) == ("501", "subtask")
    assert resolve_block(b("3", "11"), ccs, acts, parts, None) == ("500", "part-no-matching-subtask")
    assert resolve_block(b("4", "10"), ccs, acts, parts, None) == ("900", "linked-task")
    assert resolve_block(b("5", "10"), ccs, acts, parts, None) == (None, "cost-centre-not-linked")
    assert resolve_block(b("9", "10"), ccs, acts, parts, None) == (None, "no-cost-centre")
    assert asana_gid({"Custom1": "asana:12x"}) is None


def test_part_cost_centre_shape():
    cc = part_cost_centre({"gid": "222", "name": "1573.1004.B.Main\xa0Stair Frame."}, "1573")
    assert cc == {"Name": "1573.1004.B.Main Stair Frame.", "Code": "1573.1004.B", "Custom1": "asana:222",
                  "Custom2": "part", "Custom3": "1573"}


# -- cli -----------------------------------------------------------------------------
def test_cli_without_key_explains_and_stops(monkeypatch, capsys):
    monkeypatch.delenv("CHRONICLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CHRONICLE_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(cli, "load_doppler", lambda **kw: 0)
    monkeypatch.setattr(cli, "doppler_cli", lambda: None)
    assert cli.main(["check"]) == 2
    assert "CHRONICLE_CLIENT_ID" in capsys.readouterr().out


def test_cli_setup_dry_run_plans_without_writing(monkeypatch, tmp_path, capsys):
    plan = {"locations": [{"id": "L1", "lat": 51.5, "lng": -0.1}],
            "projects": [{"name": "1087 - Langley St KPF - 1037", "locationId": "L1", "asana_job": "111"}]}
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.setenv("CHRONICLE_CLIENT_ID", "id")
    monkeypatch.setenv("CHRONICLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(cli, "load_doppler", lambda **kw: 0)
    monkeypatch.setattr(cli, "doppler_cli", lambda: None)
    monkeypatch.setattr(cli, "make_asana", lambda log: None)
    http = FakeHttp({("POST", "/token"): token_ok, ("GET", "/api/CostCentres"): [], ("GET", "/api/Activities"): []})
    real = cli.make_client
    monkeypatch.setattr(cli, "make_client", lambda cfg, dry_run, log, max_wait=None: Chronicle(
        "id", "secret", dry_run=dry_run, log=log, http=http))
    assert cli.main(["setup", "--sites", str(p), "--parts", "none"]) == 0
    out = capsys.readouterr().out
    assert "cost centres +1" in out and "1087" in out and "Dry run" in out
    assert all(m == "GET" or p == "/token" for m, p, _ in http.calls)
    assert real is not None
