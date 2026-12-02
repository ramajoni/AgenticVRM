"""Console accounts: username + password sign-in, first-admin setup, lockout, admin user management, and approvals
recorded under the signed-in username (maker-checker) - no network."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from vrm.builder import api as policies_api
from vrm.channels.dispatch import Dispatcher
from vrm.console import api as console_api
from vrm.console.accounts import Accounts, hash_password, verify_password
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store

KEY = "console-master-key"
H = {"X-Console": "1"}


@pytest.fixture
def env(tmp_path):
    eng = Engine(load_config("config/sbi_securities_poc.yaml"), Store(":memory:"), FakeLLM())
    clock = SimpleNamespace(t=1_800_000_000.0)
    accounts = Accounts(eng.store, "session-secret", KEY, clock=lambda: clock.t)
    app = FastAPI()
    app.include_router(accounts.router)
    app.include_router(policies_api.make_router(eng, KEY, accounts=accounts, upload_dir=tmp_path / "u",
                                                published_dir=tmp_path / "p"))
    app.include_router(console_api.make_router(eng, Dispatcher(), None, KEY, accounts=accounts))
    return SimpleNamespace(app=app, eng=eng, clock=clock)


def browser(env):
    return TestClient(env.app)


def setup_admin(env, client=None):
    client = client or browser(env)
    r = client.post("/api/session/setup", headers=H, json={"console_key": KEY, "username": "Asha.Admin",
                                                            "name": "Asha", "password": "correct horse 42"})
    assert r.status_code == 200, r.text
    return client


def test_passwords_are_salted_hashes():
    stored = hash_password("correct horse 42")
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert stored != hash_password("correct horse 42")  # a new salt every time
    assert verify_password("correct horse 42", stored) and not verify_password("wrong", stored)


def test_first_admin_needs_the_console_key_and_happens_once(env):
    client = browser(env)
    assert client.get("/api/session").json() == {"user": None, "setup_needed": True}
    bad = client.post("/api/session/setup", headers=H, json={"console_key": "guess", "username": "x.admin",
                                                              "name": "X", "password": "correct horse 42"})
    assert bad.status_code == 401
    setup_admin(env, client)
    assert client.get("/api/session").json()["user"] == {"username": "asha.admin", "name": "Asha", "role": "admin"}
    again = browser(env).post("/api/session/setup", headers=H, json={"console_key": KEY, "username": "eve.admin",
                                                                      "name": "Eve", "password": "correct horse 42"})
    assert again.status_code == 409


def test_sign_in_session_and_the_csrf_header(env):
    setup_admin(env)
    client = browser(env)
    assert client.get("/api/overview", headers=H).status_code == 401  # not signed in
    assert client.post("/api/session/login", headers=H, json={"username": "asha.admin", "password": "nope"}).status_code == 401
    r = client.post("/api/session/login", headers=H, json={"username": "Asha.Admin", "password": "correct horse 42"})
    assert r.status_code == 200 and r.json()["user"]["username"] == "asha.admin"
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert client.get("/api/overview", headers=H).status_code == 200
    assert client.get("/api/overview").status_code == 401  # the cookie alone (e.g. from another site) is not enough
    assert client.post("/api/session/login", json={"username": "asha.admin", "password": "x"}).status_code == 400
    client.post("/api/session/logout", headers=H)
    assert client.get("/api/overview", headers=H).status_code == 401
    assert browser(env).get("/api/overview", headers={"X-Console-Key": KEY}).status_code == 200  # scripts


def test_sessions_expire_and_wrong_passwords_lock_the_account(env):
    client = setup_admin(env)
    env.clock.t += 13 * 3600
    assert client.get("/api/overview", headers=H).status_code == 401  # 12-hour session
    other = browser(env)
    for _ in range(5):
        assert other.post("/api/session/login", headers=H, json={"username": "asha.admin", "password": "x"}).status_code == 401
    locked = other.post("/api/session/login", headers=H, json={"username": "asha.admin", "password": "correct horse 42"})
    assert locked.status_code == 429
    env.clock.t += 601
    assert other.post("/api/session/login", headers=H,
                      json={"username": "asha.admin", "password": "correct horse 42"}).status_code == 200


def test_admin_manages_users_and_rms_cannot(env):
    admin = setup_admin(env)
    weak = admin.post("/api/users", headers=H, json={"username": "ravi.rm", "name": "Ravi", "password": "short"})
    assert weak.status_code == 422
    r = admin.post("/api/users", headers=H, json={"username": "ravi.rm", "name": "Ravi", "role": "rm",
                                                  "password": "temporary pass 1"})
    assert r.status_code == 201 and r.json()["role"] == "rm"
    rm = browser(env)
    rm.post("/api/session/login", headers=H, json={"username": "ravi.rm", "password": "temporary pass 1"})
    assert rm.get("/api/users", headers=H).status_code == 403
    assert rm.post("/api/session/password", headers=H, json={"current": "temporary pass 1",
                                                              "password": "my own secret 9"}).status_code == 200
    assert admin.post("/api/users/asha.admin/disable", headers=H).status_code == 409  # not yourself
    assert admin.post("/api/users/ravi.rm/disable", headers=H).status_code == 200
    assert rm.get("/api/overview", headers=H).status_code == 401  # a disabled account is signed out at once


def test_a_change_must_be_approved_by_someone_else_who_is_signed_in(env):
    admin = setup_admin(env)
    admin.post("/api/users", headers=H, json={"username": "chandra.checker", "name": "Chandra", "role": "rm",
                                              "password": "checker pass 77"})
    fields = [f.model_dump(exclude_defaults=True) for f in env.eng.cfg.products["sample_personal_loan"].form_fields]
    draft = admin.post("/api/policies/forms", headers=H, json={
        "product_id": "sample_personal_loan", "form_mode": "chat", "fields": fields, "by": "someone else"}).json()
    detail = admin.get(f"/api/policies/{draft['id']}", headers=H).json()
    assert detail["uploaded_by"] == "asha.admin"  # the signed-in maker, not the typed name
    mine = admin.post(f"/api/policies/{draft['id']}/publish", headers=H, json={"approver": "chandra.checker"})
    assert mine.status_code == 409  # typing another name does not help: the signed-in user approves
    checker = browser(env)
    checker.post("/api/session/login", headers=H, json={"username": "chandra.checker", "password": "checker pass 77"})
    done = checker.post(f"/api/policies/{draft['id']}/publish", headers=H, json={})
    assert done.status_code == 200
    assert admin.get(f"/api/policies/{draft['id']}", headers=H).json()["approved_by"] == "chandra.checker"
