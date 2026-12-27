"""Behaviour of the web interface for a logged-in user."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from cellwatch.api.queries import MAX_POINTS, bucket_seconds
from cellwatch.ingest import store
from cellwatch.ingest.webhook import WebhookError, parse_url, resolve_public
from conftest import Factory, wait_until
from helpers import START, Conn, simulated, store_all, to_batches

Login = Callable[[str, str], TestClient]


def test_alert_lifecycle_with_audit(factory: Factory, ingest_conn: Conn, login: Login) -> None:
    company = factory.company(users=True)
    alert_id = store.open_alert(ingest_conn, company.device, "A1", 7, START, 60, {"limit_mv": 50})
    client = login(company.technician, company.password)
    page = client.get(f"/alerts/{alert_id}").text
    assert "Imbalance at rest, cell 7" in page
    assert client.post(
        f"/alerts/{alert_id}/acknowledge", data={"comment": "<b>on my way</b>"}
    ).status_code == 303  # fmt: skip
    assert client.post(f"/alerts/{alert_id}/acknowledge", data={"comment": ""}).status_code == 409
    client.post(f"/alerts/{alert_id}/resolve", data={"comment": "busbar tightened"})
    assert client.post(f"/alerts/{alert_id}/resolve", data={"comment": ""}).status_code == 409
    page = client.get(f"/alerts/{alert_id}").text
    assert "&lt;b&gt;on my way&lt;/b&gt;" in page
    assert "busbar tightened" in page
    rows = factory.conn.execute(
        "SELECT old_state, new_state, comment, user_id IS NOT NULL FROM alert_events "
        "WHERE alert_id = %s ORDER BY id", (alert_id,),
    ).fetchall()  # fmt: skip
    assert rows == [
        (None, "open", "Raised by CellWatch", False),
        ("open", "acknowledged", "<b>on my way</b>", True),
        ("acknowledged", "resolved", "busbar tightened", True),
    ]


def test_sites_are_sorted_critical_first_and_delay_is_shown(
    factory: Factory, ingest_conn: Conn, login: Login
) -> None:
    company = factory.company(users=True)
    manager = login(company.manager, company.password)
    manager.post("/settings/sites", data={"name": "AAA quiet", "city": "Ulm"})
    recent = datetime.now(UTC) - timedelta(seconds=30)
    store_all(ingest_conn, company.device, to_batches(simulated("healthy", 20, recent)))
    page = manager.get(f"/sites/{company.site_id}").text
    assert "Data delayed" not in page
    assert page.count("<title>Cell ") == 16
    store.open_alert(ingest_conn, company.device, "A2", 5, recent, 160, {})
    listing = manager.get("/sites").text
    assert listing.index(f"Site of {company.tenant_id}<") < listing.index("AAA quiet<")


def test_data_delayed_banner(factory: Factory, ingest_conn: Conn, login: Login) -> None:
    company = factory.company(users=True)
    old = datetime.now(UTC) - timedelta(minutes=6)
    store_all(ingest_conn, company.device, to_batches(simulated("healthy", 20, old)))
    client = login(company.technician, company.password)
    assert "Data delayed" in client.get(f"/sites/{company.site_id}").text


def refresh_minutes(conn: Conn) -> None:
    """What the policy does every minute. Only one refresh can run, so wait for the policy's."""

    def refreshed() -> bool:
        try:
            conn.execute(
                "CALL refresh_continuous_aggregate('pack_minutes', %s, %s)",
                (START, START + timedelta(hours=1)),
            )
        except psycopg.errors.LockNotAvailable:
            return False
        return True

    wait_until(refreshed, 30, "pack_minutes was not refreshed")


def test_chart_data(factory: Factory, ingest_conn: Conn, login: Login) -> None:
    company = factory.company(users=True)
    store_all(ingest_conn, company.device, to_batches(simulated("healthy", 300)))
    client = login(company.technician, company.password)

    def get(start: datetime, end: datetime) -> dict[str, Any]:
        params = {"from": start.isoformat(), "to": end.isoformat()}
        response = client.get(f"/api/sites/{company.site_id}/cells", params=params)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    fine = get(START, START + timedelta(minutes=5))
    assert len(fine["t"]) == 300
    assert fine["soc"][0] == 30
    assert (fine["limit_mv"], fine["strong_mv"], fine["rest_a"]) == (50, 150, 2.0)
    assert fine["temp_limit_c"] == 50.0
    # A temperature frame every 5 s, in the bucket of its second, and nothing made up in between.
    assert [value is not None for value in fine["temp"][:6]] == [
        True,
        False,
        False,
        False,
        False,
        True,
    ]
    assert 23 < fine["temp"][0] < 26
    # A wide range is served by the continuous aggregate. Rows older than its last refresh are
    # not visible there until the next one, so the test does not rely on when the policy runs.
    refresh_minutes(factory.conn)
    coarse = get(START - timedelta(days=10), START + timedelta(days=10))
    assert 0 < len(coarse["t"]) <= 2
    assert max(coarse["delta_max"]) == max(fine["delta_max"])
    assert max(coarse["temp"]) == max(value for value in fine["temp"] if value is not None)
    url = f"/api/sites/{company.site_id}/cells"
    reversed_range = "from=2026-12-02T00:00:00Z&to=2026-12-01T00:00:00Z"
    too_long, no_time_zone = "from=2020-01-01T00:00:00Z", "from=2026-12-01T00:00:00"
    for query in (reversed_range, too_long, no_time_zone, "from=nonsense"):
        assert client.get(f"{url}?{query}").status_code == 422


def test_wide_chart_includes_live_data(factory: Factory, ingest_conn: Conn, login: Login) -> None:
    """The policy leaves out the last two minutes. The view adds them from the samples."""
    refresh_minutes(factory.conn)
    company = factory.company(users=True)
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=60)
    store_all(ingest_conn, company.device, to_batches(simulated("healthy", 60, start)))
    client = login(company.technician, company.password)
    end = start + timedelta(days=1)
    params = {"from": (end - timedelta(days=20)).isoformat(), "to": end.isoformat()}
    chart = client.get(f"/api/sites/{company.site_id}/cells", params=params).json()
    assert chart["bucket_s"] >= 60
    assert 0 < len(chart["t"]) <= 2


@pytest.mark.parametrize("seconds", [1, 1999, 2000, 2001, 86_400, 7 * 86_400, 366 * 86_400])
def test_chart_never_exceeds_2000_points(seconds: int) -> None:
    bucket = bucket_seconds(START, START + timedelta(seconds=seconds))
    assert seconds // bucket + 2 <= MAX_POINTS + 1
    assert -(-seconds // bucket) + 1 <= MAX_POINTS
    assert bucket < 60 or bucket % 60 == 0


def test_thresholds(factory: Factory, ingest_conn: Conn, login: Login) -> None:
    company = factory.company(users=True)
    client = login(company.manager, company.password)
    url = f"/sites/{company.site_id}/thresholds"
    form = {"A1.limit_mv": "35", "A1.duration_s": "300", "A6.silent_s": "1800"}
    assert client.put(url, data=form).status_code == 200
    params = store.load_params(ingest_conn, company.site_id)
    assert (params.a1.limit_mv, params.a1.soc_max, params.a6.silent_s) == (35, 90, 1800)
    for bad in ({"A1.limit_mv": "-1"}, {"A1.limit_mv": "x"}, {"A9.limit_mv": "5"}, {},
                {"A1.nonsense": "5"}, {"A1.soc_min": "90", "A1.soc_max": "20"}):  # fmt: skip
        assert client.put(url, data=bad).status_code == 422
    assert store.load_params(ingest_conn, company.site_id) == params


def test_users_and_sites(factory: Factory, login: Login) -> None:
    company = factory.company(users=True)
    client = login(company.manager, company.password)
    new = {"email": f"New@{company.tenant_id}.example", "password": "another long password",
           "role": "technician"}  # fmt: skip
    assert client.post("/settings/users", data=new).status_code == 303
    assert client.post("/settings/users", data=new).status_code == 409
    assert client.post("/settings/users", data=new | {"password": "short"}).status_code == 422
    assert client.post("/settings/users", data=new | {"role": "operator"}).status_code == 422
    login(new["email"], new["password"])
    assert client.get("/settings").status_code == 200


def test_health_and_headers(factory: Factory, login: Login) -> None:
    company = factory.company(users=True)
    client = login(company.manager, company.password)
    assert client.get("/readyz").json() == {"status": "ready"}
    page = client.get("/sites")
    assert "default-src 'self'" in page.headers["Content-Security-Policy"]
    assert page.headers["Cache-Control"] == "no-store"
    assert "httponly" in login(company.manager, company.password).get("/login").headers.get(
        "set-cookie", "httponly"
    )
    assert client.get("/sites/abc").status_code == 404
    assert client.get("/sites/99999999999999").status_code == 404


@pytest.mark.parametrize(
    "url",
    ["http://example.com/", "https://user:pw@example.com/", "https://", "ftp://example.com",
     "https://example.com:99999/"],
)  # fmt: skip
def test_webhook_url_must_be_https(url: str) -> None:
    with pytest.raises(WebhookError):
        parse_url(url)


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254", "0.0.0.0", "::1",
     "fe80::1", "fd00::1", "::ffff:127.0.0.1", "localhost", "100.64.0.1", "224.0.0.1"],
)  # fmt: skip
def test_webhook_must_not_reach_internal_addresses(host: str) -> None:
    with pytest.raises(WebhookError):
        resolve_public(host, 443)


def test_webhook_accepts_a_public_address() -> None:
    assert resolve_public("93.184.215.14", 443) == "93.184.215.14"


def test_cell_summary_names_the_cell_and_compares_with_the_last_rest(
    factory: Factory, ingest_conn: Conn, login: Login
) -> None:
    loose, healthy = factory.company(users=True), factory.company(users=True)
    # The simulated solar charge starts at 10:00. Ten seconds of rest, then ten under load.
    before_charge = 10 * 3600 - 10
    frames = simulated("high_resistance", 20, START, start_second=before_charge)
    store_all(ingest_conn, loose.device, to_batches(frames))
    page = login(loose.technician, loose.password).get(f"/sites/{loose.site_id}").text
    assert 'class="cell-summary is-bad"' in page
    assert "<strong>Cell 5 is " in page
    assert "mV above the other cells.</strong>" in page
    assert "At the last rest (01 Dec, 00:00 UTC) it was level with the others" in page
    assert "extra resistance in this cell or its connection" in page
    assert page.count('class="issue') == 1  # only this bar is coloured
    assert '<g transform="translate(160 18)" class="issue is-bad">' in page  # the fifth bar, red

    store_all(ingest_conn, healthy.device, to_batches(simulated("healthy", 20)))
    page = login(healthy.technician, healthy.password).get(f"/sites/{healthy.site_id}").text
    assert 'class="cell-summary is-ok"' in page
    assert "<strong>No cell stands out.</strong>" in page
    assert "Likely cause" not in page
    assert 'class="issue' not in page


def test_temperature_is_shown_on_the_site_and_on_its_alert(
    factory: Factory, ingest_conn: Conn, login: Login
) -> None:
    company = factory.company(users=True)
    # The simulated fault heats sensor 2 to 56 degrees within ten minutes. Start after that.
    hot = to_batches(simulated("overtemp", 120, start_second=900))
    (alert_id,) = store_all(ingest_conn, company.device, hot)
    client = login(company.technician, company.password)
    page = client.get(f"/sites/{company.site_id}").text
    assert "<dt>Temperature</dt>" in page
    assert '<span class="bad">56.0</span> <small>°C, sensor 2</small>' in page
    page = client.get(f"/alerts/{alert_id}").text
    assert "<dt>Measured when it opened</dt>" in page
    assert '<span class="bad">56.0</span> <small>°C, sensor 2</small>' in page
    assert "<dt>Limit</dt><dd>50.0 <small>°C</small></dd>" in page
    assert 'data-temp-limit="50.0"' in page
    assert 'data-chart="temp"' in page

    cool = factory.company(users=True)
    store_all(ingest_conn, cool.device, to_batches(simulated("healthy", 20)))
    page = login(cool.technician, cool.password).get(f"/sites/{cool.site_id}").text
    assert "<dt>Temperature</dt>" in page
    assert 'class="bad"' not in page.split("<dt>Temperature</dt>")[1].split("</dd>")[0]
