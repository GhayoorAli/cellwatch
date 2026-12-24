"""Every endpoint with the wrong tenant, the wrong role and without a login."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from cellwatch.ingest import store
from conftest import Company, Factory, csrf
from helpers import START, Conn, simulated, store_all, to_batches

Login = Callable[[str, str], TestClient]

PUBLIC = {("GET", "/healthz"), ("GET", "/readyz"), ("GET", "/"), ("GET", "/login"),
          ("POST", "/login"), ("POST", "/logout")}  # fmt: skip
# Endpoints with an ID, and the form that would succeed for the owner.
BY_ID: dict[tuple[str, str], dict[str, str]] = {
    ("GET", "/sites/{site_id}"): {},
    ("GET", "/api/sites/{site_id}/cells"): {},
    ("PUT", "/sites/{site_id}/thresholds"): {"A2.limit_mv": "200"},
    ("GET", "/alerts/{alert_id}"): {},
    ("POST", "/alerts/{alert_id}/acknowledge"): {"comment": "x"},
    ("POST", "/alerts/{alert_id}/resolve"): {"comment": "x"},
    ("POST", "/settings/users/{user_id}/active"): {"active": "false"},
}
LISTS = ("/sites", "/alerts", "/alerts?show=all", "/settings")
MANAGER_ONLY = {
    ("GET", "/settings"): {},
    ("POST", "/settings/sites"): {"name": "New", "city": "Ulm"},
    ("POST", "/settings/users"): {"email": "n@n.example", "password": "long enough password",
                                  "role": "technician"},
    ("POST", "/settings/webhook"): {"url": ""},
    ("PUT", "/sites/{site_id}/thresholds"): {"A2.limit_mv": "200"},
    ("POST", "/settings/users/{user_id}/active"): {"active": "false"},
}  # fmt: skip


@pytest.fixture
def pair(factory: Factory, ingest_conn: Conn) -> tuple[Company, Company, dict[str, int]]:
    """Two companies, and the object IDs of the second one."""
    a, b = factory.company(users=True), factory.company(users=True)
    for company in (a, b):
        store_all(ingest_conn, company.device, to_batches(simulated("healthy", 5)))
    alert_id = store.open_alert(ingest_conn, b.device, "A1", 7, START, 60, {"limit_mv": 50})
    assert alert_id
    row = factory.conn.execute("SELECT id FROM users WHERE email = %s", (b.technician,)).fetchone()
    assert row
    return a, b, {"site_id": b.site_id, "alert_id": alert_id, "user_id": row[0]}


def test_every_route_is_covered_here(web: Any) -> None:
    routes: set[tuple[str, str]] = set()

    def collect(items: Any) -> None:
        for route in items:
            if isinstance(route, APIRoute):
                routes.update((method, route.path) for method in route.methods)
            elif hasattr(route, "original_router"):
                collect(route.original_router.routes)

    collect(web.routes)
    lists = {("GET", path) for path in ("/sites", "/alerts")}
    assert routes == PUBLIC | set(BY_ID) | set(MANAGER_ONLY) | lists


@pytest.mark.parametrize("route", BY_ID)
def test_object_of_another_tenant_is_404(
    route: tuple[str, str], pair: tuple[Company, Company, dict[str, int]], login: Login,
    factory: Factory,
) -> None:  # fmt: skip
    a, b, ids = pair
    method, path = route
    stranger = login(a.manager, a.password)
    response = stranger.request(method, path.format(**ids), data=BY_ID[route] or None)
    missing = stranger.request(
        method, path.format(site_id=10**6, alert_id=10**6, user_id=10**6), data=BY_ID[route] or None
    )
    assert response.status_code == missing.status_code == 404
    assert response.text == missing.text, "the answer must not reveal that the object exists"
    state = factory.conn.execute(
        "SELECT a.state, u.active, (SELECT count(*) FROM thresholds WHERE site_id = a.site_id) "
        "FROM alerts a, users u WHERE a.id = %s AND u.id = %s", (ids["alert_id"], ids["user_id"]),
    ).fetchone()  # fmt: skip
    assert state == ("open", True, 0)
    owner = login(b.manager, b.password)
    accepted = owner.request(method, path.format(**ids), data=BY_ID[route] or None)
    assert accepted.status_code in (200, 303), "the same request must work for the owner"


@pytest.mark.parametrize("path", LISTS)
def test_lists_show_only_own_objects(
    path: str, pair: tuple[Company, Company, dict[str, int]], login: Login
) -> None:
    a, b, _ = pair
    html = login(a.manager, a.password).get(path).text
    for secret in (f"Site of {b.tenant_id}<", b.manager, b.technician, b.device_name):
        assert secret not in html
    assert f"Company {a.tenant_id}<" in html


@pytest.mark.parametrize("route", [*BY_ID, *MANAGER_ONLY, ("GET", "/sites"), ("GET", "/alerts")])
def test_login_is_required(route: tuple[str, str], web: Any) -> None:
    method, path = route
    client = TestClient(web, follow_redirects=False)
    response = client.request(method, path.format(site_id=1, alert_id=1, user_id=1))
    assert response.status_code == (401 if path.startswith("/api/") else 303)


@pytest.mark.parametrize("route", MANAGER_ONLY)
def test_technician_cannot_change_settings(
    route: tuple[str, str], pair: tuple[Company, Company, dict[str, int]], login: Login
) -> None:
    _, b, ids = pair
    method, path = route
    client = login(b.technician, b.password)
    response = client.request(method, path.format(**ids), data=MANAGER_ONLY[route] or None)
    assert response.status_code == 403


@pytest.mark.parametrize("route", [r for r in (*BY_ID, *MANAGER_ONLY) if r[0] != "GET"])
def test_csrf_token_is_required(
    route: tuple[str, str], pair: tuple[Company, Company, dict[str, int]], login: Login
) -> None:
    _, b, ids = pair
    method, path = route
    client = login(b.manager, b.password)
    form = BY_ID.get(route) or MANAGER_ONLY.get(route)
    for token in (None, "wrong"):
        client.headers.pop("X-CSRF-Token", None)
        if token:
            client.headers["X-CSRF-Token"] = token
        assert client.request(method, path.format(**ids), data=form).status_code == 403


def test_session_ends_with_deactivation_and_password_change(factory: Factory, login: Login) -> None:
    company = factory.company(users=True)
    client = login(company.technician, company.password)
    assert client.get("/sites").status_code == 200
    for change in ("active = false", "active = true, password_hash = 'other'"):
        factory.conn.execute(f"UPDATE users SET {change} WHERE email = %s", (company.technician,))
        assert client.get("/sites").status_code == 303


def test_forged_cookie_is_refused(web: Any, factory: Factory, login: Login) -> None:
    company = factory.company(users=True)
    good = login(company.manager, company.password).cookies["cw_session"]
    client = TestClient(web, follow_redirects=False)
    client.cookies["cw_session"] = good[:-3] + "abc"
    assert client.get("/sites").status_code == 303


def test_login_errors_do_not_reveal_accounts_and_are_throttled(web: Any, factory: Factory) -> None:
    company = factory.company(users=True)
    client = TestClient(web, follow_redirects=False)

    def attempt(email: str, password: str) -> tuple[int, str]:
        token = csrf(client.get("/login").text)
        response = client.post(
            "/login", data={"email": email, "password": password, "csrf_token": token}
        )
        return response.status_code, response.text.replace(csrf(response.text), "") if (
            response.status_code != 303
        ) else ""

    assert attempt(company.manager, "wrong") == attempt("nobody@nowhere.example", "wrong")
    for _ in range(4):
        attempt(company.manager, "wrong")
    assert attempt(company.manager, company.password)[0] == 429
