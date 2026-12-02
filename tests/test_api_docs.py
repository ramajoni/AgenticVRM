"""The integration API documents itself (OpenAPI), and the documented shapes are the ones the code returns."""
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store
from vrm.integrations import api_docs, cases_api
from vrm.integrations.delivery import build_package

KEY = "case-key"


def make():
    cfg = load_config("config/sbi_securities_poc.yaml")
    now = datetime(2026, 12, 1, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    eng = Engine(cfg, Store(":memory:"), FakeLLM(), clock=lambda: now)
    app = FastAPI(title="Ajoni Virtual RM API", description=api_docs.DESCRIPTION, openapi_tags=api_docs.TAGS)
    api_docs.document_outbound(app)
    linker = lambda case: {"web": f"https://vrm.example.in/chat?t=T-{case.urid}", "telegram": None,  # noqa: E731
                           "token": f"T-{case.urid}", "primary": f"https://vrm.example.in/chat?t=T-{case.urid}"}
    app.include_router(cases_api.make_router(eng, KEY, linker=linker))
    return app, eng


def ref(response: dict) -> str:
    return response["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]


def test_the_case_api_declares_its_key_shapes_and_errors():
    app, _ = make()
    spec = app.openapi()
    scheme = spec["components"]["securitySchemes"]["CaseApiKey"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", "X-Api-Key")
    create = spec["paths"]["/cases"]["post"]
    assert create["security"] == [{"CaseApiKey": []}] and create["tags"] == ["Cases"]
    assert ref(create["requestBody"]) == "CaseIn" and create["summary"]
    assert ref(create["responses"]["201"]) == ref(create["responses"]["200"]) == "CaseCreated"
    assert ref(create["responses"]["401"]) == "ApiError"
    status = spec["paths"]["/cases/{urid}"]["get"]
    assert ref(status["responses"]["200"]) == "CaseStatus" and "404" in status["responses"]
    assert spec["components"]["schemas"]["CaseIn"]["examples"][0]["application_no"]
    assert "Integration in three steps" in spec["info"]["description"]


def test_the_receiving_system_contract_is_listed_under_webhooks():
    app, _ = make()
    hooks = app.openapi()["webhooks"]
    post = hooks["delivery-package"]["post"]
    assert ref(post["requestBody"]) == "DeliveryPackage" and ref(post["responses"]["201"]) == "Ack"
    assert {p["name"] for p in post["parameters"]} == {"x-api-key", "idempotency-key"}
    assert "404" in hooks["delivery-check"]["get"]["responses"]


def test_documented_shapes_match_what_the_code_returns():
    app, eng = make()
    client = TestClient(app)
    body = {"crm_ref": "LEAD-1", "application_no": "SBI-LN-1", "product_id": "sample_personal_loan",
            "customer": {"name": "Ravi Kumar Sharma", "email": "ravi@example.com"}, "profile": {"employment_type": "salaried"}}
    assert client.post("/cases", json=body).status_code == 401
    made = client.post("/cases", json=body, headers={"X-Api-Key": KEY})
    assert made.status_code == 201
    case = eng.store.get_case_by_urid(made.json()["urid"])
    raw = cases_api.case_status(eng, case)
    assert set(cases_api.CaseStatus.model_fields) == set(raw)  # nothing returned is left undocumented
    assert set(made.json()) == set(raw) | {"link", "created"}
    assert set(api_docs.DeliveryPackage.model_fields) == set(build_package(eng, case))
    assert client.post("/cases", json=body, headers={"X-Api-Key": KEY}).status_code == 200  # same loan, same case
    missing = client.get("/cases/VRM000000-AAAAAA", headers={"X-Api-Key": KEY})
    assert missing.status_code == 404 and missing.json() == {"detail": "no such case"}
