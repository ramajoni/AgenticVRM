"""Policy PDF -> configuration construction, on the synthetic multi-product SOP - no network.

PoC acceptance scenario 1: upload a sample policy and generate a traceable configuration; ambiguous rules block
publication.
"""
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from tests.policy_fixture import sample_extraction
from vrm.builder import api as policies_api, construction
from vrm.core.config import load_config, parse_config
from vrm.core.engine import Engine
from vrm.core.store import Store

PDF = Path("config/policies/sample_lending_programs.pdf")
KEY = {"X-Console-Key": "ck"}


@pytest.fixture(scope="module")
def pages():
    if not PDF.exists():
        import subprocess, sys
        subprocess.run([sys.executable, "scripts/make_sample_policy.py"], check=True)
    return construction.page_texts(PDF.read_bytes())


def test_quotes_are_checked_against_the_pdf(pages):
    assert len(pages) == 5
    ok = construction.Source(page=2, quote="bank statements for the last 3 months")  # spans a line break
    assert construction.locate(pages, ok) == ("ok", 2)
    assert construction.locate(pages, construction.Source(page=4, quote="bank statements for the last 3 months"))[0] == "wrong_page"
    assert construction.locate(pages, construction.Source(page=2, quote="a co-applicant is required"))[0] == "not_found"


def test_every_product_traceable_and_unexecutable_items_flagged(pages):
    ex = sample_extraction()
    issues = construction.extraction_issues(ex, pages)
    assert not [i for i in issues if i["kind"] == "missing"], "every quote in the fixture is verbatim"
    unsupported = sorted(i["text"].split('"')[1] for i in issues if i["kind"] == "unsupported")
    assert unsupported == ["Certificate of incorporation", "Demat holding statement", "Overseas address proof",
                           "Partnership deed"]
    blocking = [i for i in issues if i["severity"] == "blocking"]
    assert {i["kind"] for i in blocking} == {"unsupported", "ambiguous", "conflict"} and len(blocking) == 6
    fabricated = sample_extraction()
    fabricated.products[0].documents[1].source.quote = "two salary slips signed by the employer"
    assert any(i["kind"] == "missing" and "Latest salary slip" in i["text"]
               for i in construction.extraction_issues(fabricated, pages))


def test_generated_configuration_per_product(pages):
    base = load_config("config/sbi_securities_poc.yaml")
    cfg = parse_config(construction.build_config_yaml(sample_extraction(), base))
    assert list(cfg.products) == ["sample_personal_loan", "loan_against_securities", "sample_business_loan"]
    assert cfg.consent.required and cfg.destination and cfg.client.name == base.client.name  # tenant settings kept
    las = cfg.products["loan_against_securities"]
    assert [d.id for d in las.documents] == ["pan", "address_proof", "nri_passport"]  # unsupported ones left out
    assert las.documents[2].when == {"residential_status": "nri"}  # nri_passport
    pl = cfg.products["sample_personal_loan"]
    assert "employment_type" not in [f.id for f in pl.form_fields]  # asked in chat, not on the form
    assert pl.form_fields[0].prefill == "full_name"
    income = next(f for f in pl.form_fields if f.id == "monthly_income")
    assert income.when == {"employment_type": "salaried"}  # conditional information becomes a conditional field
    assert construction.config_issues(cfg) == []
    forms_by_type = {tuple(r["applicant"].values()): r["form"] for r in construction.simulate(cfg)
                     if r["product_id"] == "sample_personal_loan"}
    assert any("Net monthly income (Rs)" in f for f in forms_by_type.values())
    assert any("Net monthly income (Rs)" not in f for f in forms_by_type.values())  # not asked of the self-employed


def test_a_form_field_depending_on_a_fact_never_asked_is_blocking():
    cfg_yaml = construction.build_config_yaml(sample_extraction(), load_config("config/sbi_securities_poc.yaml"))
    field = "verify_against: net_monthly_income\n      when:\n        employment_type: salaried"
    assert field in cfg_yaml
    broken = cfg_yaml.replace(field, field.replace("salaried", "retired"), 1)
    issues = construction.config_issues(parse_config(broken))
    assert any("Form field Net monthly income (Rs) depends on employment_type = retired" in i["text"]
               for i in issues)


def test_simulation_shows_each_applicant_type_its_checklist():
    cfg = parse_config(construction.build_config_yaml(sample_extraction(), load_config("config/sbi_securities_poc.yaml")))
    rows = {(r["product_id"], tuple(r["applicant"].values())): r["documents"] for r in construction.simulate(cfg)}
    assert rows[("sample_personal_loan", ("Salaried",))] == ["PAN card", "Latest salary slip", "Bank statement, last 3 months"]
    assert rows[("sample_personal_loan", ("Self-employed",))] == ["PAN card", "Income tax return (ITR), latest year",
                                                                 "GST registration certificate"]
    assert "Passport" in rows[("loan_against_securities", ("NRI",))]
    assert "Passport" not in rows[("loan_against_securities", ("Resident Indian",))]
    assert len([k for k in rows if k[0] == "sample_business_loan"]) == 3


def test_reviewer_edits_are_rechecked():
    cfg_yaml = construction.build_config_yaml(sample_extraction(), load_config("config/sbi_securities_poc.yaml"))
    broken = cfg_yaml.replace("residential_status: nri", "residential_status: overseas")
    issues = construction.config_issues(parse_config(broken))
    assert any("overseas" in i["text"] and i["severity"] == "blocking" for i in issues)


# ---------------------------------------------------------------- the console flow, end to end
@pytest.fixture
def api(tmp_path):
    base = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(base, Store(":memory:"), FakeLLM())

    async def extractor(pdf, pages, name):
        return sample_extraction()

    app = FastAPI()
    app.include_router(policies_api.make_router(eng, "ck", upload_dir=tmp_path / "uploads",
                                                published_dir=tmp_path / "published", extractor=extractor))
    return TestClient(app), eng, tmp_path


def upload(client, by="maker"):
    r = client.post(f"/api/policies?filename=sample.pdf&uploaded_by={by}", content=PDF.read_bytes(), headers=KEY)
    assert r.status_code == 202, r.text
    draft_id = r.json()["id"]
    for _ in range(50):
        d = client.get(f"/api/policies/{draft_id}", headers=KEY).json()
        if d["status"] != "extracting":
            return d
        time.sleep(0.05)
    raise AssertionError("extraction never finished")


def test_ambiguous_rules_block_publication_until_decided(api, pages):
    client, eng, tmp = api
    old_version = eng.cfg.version
    case = eng.create_linked_case("CRM-1", "sample_personal_loan", "Ravi", {})  # in flight on the old config
    assert client.post("/api/policies", content=b"not a pdf", headers=KEY).status_code == 400
    assert client.get("/api/policies", headers={"X-Console-Key": "wrong"}).status_code == 401

    d = upload(client)
    assert d["status"] == "draft" and d["blocking_open"] == 6 and d["pages"] == 5
    las = next(p for p in d["products"] if p["id"] == "loan_against_securities")
    demat = next(x for x in las["documents"] if x["id"] == "demat_statement")
    assert demat["included"] is False and demat["source"] == {"page": 3, "quote": "a recent demat holding statement",
                                                               "verified": True, "found_on": 3}
    assert next(x for x in las["documents"] if x["id"] == "nri_passport")["applies"] == "residential status: NRI"

    r = client.post(f"/api/policies/{d['id']}/publish", json={"approver": "checker"}, headers=KEY)
    assert r.status_code == 409 and "6 blocking issue(s)" in r.text  # scenario 1: ambiguity blocks publication

    # the reviewer fixes the age conflict in the configuration and records decisions on the rest
    fixed = d["config_yaml"].replace("min_age: 25", "min_age: 25  # SOP 6.1 governs over Annex A")
    d = client.put(f"/api/policies/{d['id']}/config", json={"yaml": fixed}, headers=KEY).json()
    assert d["edited"] == 1
    for issue in [i for i in d["issues"] if i["severity"] == "blocking"]:
        d = client.post(f"/api/policies/{d['id']}/issues/{issue['key']}/resolve", headers=KEY,
                        json={"note": "Collected by the RM outside the Virtual RM for the PoC", "by": "policy owner"}).json()
    assert d["blocking_open"] == 0

    same = client.post(f"/api/policies/{d['id']}/publish", json={"approver": "Maker"}, headers=KEY)
    assert same.status_code == 409 and "someone other" in same.text  # maker-checker
    r = client.post(f"/api/policies/{d['id']}/publish", json={"approver": "checker", "note": "PoC sample"}, headers=KEY)
    assert r.status_code == 200, r.text
    version = r.json()["version"]
    assert eng.cfg.version == version != old_version and "loan_against_securities" in eng.cfg.products
    text = Path(r.json()["path"]).read_text(encoding="utf-8")
    assert "approved by checker" in text and "Reviewer edited the generated configuration: yes" in text
    assert eng.store.setting("active_config_version") == version
    assert eng.store.get_case_by_urid(case.urid).config_version == old_version  # the case in flight keeps its rules
    assert client.post(f"/api/policies/{d['id']}/publish", json={"approver": "checker"}, headers=KEY).status_code == 409


def test_failed_reading_can_be_retried(api):
    client, eng, tmp = api
    calls = []

    async def flaky(pdf, pages, name):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("429 no credits")
        return sample_extraction()

    app = FastAPI()
    app.include_router(policies_api.make_router(eng, "ck", upload_dir=tmp / "u2", published_dir=tmp / "p2",
                                                extractor=flaky))
    c = TestClient(app)
    d = upload(c)
    assert d["status"] == "failed" and "no credits" in d["error"]
    assert c.post(f"/api/policies/{d['id']}/retry", headers=KEY).status_code == 202
    for _ in range(50):
        d = c.get(f"/api/policies/{d['id']}", headers=KEY).json()
        if d["status"] != "extracting":
            break
        time.sleep(0.05)
    assert d["status"] == "draft" and len(d["products"]) == 3


def test_a_form_edited_in_the_console_is_approved_by_someone_else_then_runs(api):
    client, eng, tmp = api
    fields = [f.model_dump(exclude_defaults=True) for f in eng.cfg.products["sample_personal_loan"].form_fields]
    fields.insert(5, {"id": "co_applicant", "label": "Co-applicant name", "required": False,
                      "when": {"employment_type": "self_employed"}, "question": "Who is your co-applicant, if any?"})
    r = client.post("/api/policies/forms", headers=KEY, json={
        "product_id": "sample_personal_loan", "form_mode": "page", "fields": fields, "by": "maker"})
    assert r.status_code == 201, r.text
    draft = client.get(f"/api/policies/{r.json()['id']}", headers=KEY).json()
    assert draft["source"] == "console" and draft["blocking_open"] == 0
    salaried = next(row for row in draft["simulation"] if "Salaried" in row["applicant"].values())
    assert "Co-applicant name" not in salaried["form"]  # shown to self-employed applicants only
    refused = client.post(f"/api/policies/{draft['id']}/publish", headers=KEY, json={"approver": "maker"})
    assert refused.status_code == 409  # maker-checker
    done = client.post(f"/api/policies/{draft['id']}/publish", headers=KEY, json={"approver": "checker"}).json()
    product = eng.cfg.products["sample_personal_loan"]
    assert eng.cfg.version == done["version"] and product.form_mode == "page"
    assert [f.id for f in product.form_fields][5] == "co_applicant"
    assert "Published from the console: Form edit: Sample Personal Loan" in (tmp / "published" / f"{done['version']}.yaml").read_text()

    bad = client.post("/api/policies/forms", headers=KEY, json={
        "product_id": "sample_personal_loan", "form_mode": "chat", "by": "maker",
        "fields": [{"id": "tenure", "label": "Tenure", "type": "choice"}]})
    assert bad.status_code == 422 and "needs options" in bad.json()["detail"]


# ---------------------------------------------------------------- agent builder: copilot interview -> agent file
def test_the_copilot_builds_an_agent_file_from_a_policy(tmp_path, pages):
    base = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(base, Store(":memory:"), FakeLLM())

    async def extractor(pdf, pages_, name):
        return sample_extraction()

    app = FastAPI()
    app.include_router(policies_api.make_router(eng, "ck", upload_dir=tmp_path / "u", published_dir=tmp_path / "p",
                                                agents_dir=tmp_path / "agents", extractor=extractor))
    client = TestClient(app)
    draft_id = upload(client)["id"]  # the sample three-product policy PDF, read into a draft configuration
    q = client.get(f"/api/policies/agent-questions?source=draft:{draft_id}", headers=KEY).json()
    assert q["facts"]["products"] == 3 and q["questions"][0]["id"] == "kind"
    assert {o[0] for o in next(x for x in q["questions"] if x["id"] == "products")["options"]} == {
        "sample_personal_loan", "loan_against_securities", "sample_business_loan"}

    chat = client.post("/api/policies/agent-preview", headers=KEY, json={
        "source": f"draft:{draft_id}", "answers": {"kind": "chat", "products": ["sample_personal_loan"]}}).json()
    md = chat["markdown"]
    assert md.startswith("# Virtual RM: SBI Securities chat assistant")
    assert "## Facts" in md and "### Sample Personal Loan" in md and "Loan Against Securities" not in md
    assert "salaried applicants" in md and "## Guardrails" in md and "Never ask for OTPs" in md
    assert "Net monthly income (Rs) (salaried applicants only)" in md  # conditional information from the PDF

    voice = client.post("/api/policies/agent-preview", headers=KEY, json={
        "source": "active", "answers": {"kind": "voice", "escalate": ["fraud"], "never": ["secrets"],
                                        "persistence": "2", "extra": "Mention the SBI Securities app once."}}).json()
    vmd = voice["markdown"]
    assert vmd.startswith("# Ram: SBI Securities calling assistant") and "Hindi is the starting language" in vmd
    assert "{{documents_pending}}" in vmd and "{{follow_up_channel}}" in vmd and "## Agent variables" in vmd
    assert "at most 2 times" in vmd and "Mention the SBI Securities app once." in vmd
    assert "hostile" not in vmd.split("## Guardrails")[1].split("### What is never done")[0]  # only the chosen rules

    saved = client.post("/api/policies/agents", headers=KEY, json={
        "source": "active", "answers": voice["answers"], "markdown": vmd + "\nReviewed by compliance.\n"}).json()
    path = tmp_path / "agents" / Path(saved["path"]).name
    assert path.name == f"ram-voice-{saved['id']}.md" and path.read_text(encoding="utf-8").endswith("Reviewed by compliance.\n")
    assert client.get("/api/policies/agents", headers=KEY).json()[0]["name"] == "Ram"
    assert "Reviewed by compliance." in client.get(f"/api/policies/agents/{saved['id']}", headers=KEY).json()["markdown"]
    assert client.get("/api/policies/agent-questions?source=draft:999", headers=KEY).status_code == 404


def _decide_blocking(client, d, by):
    for issue in [i for i in d["issues"] if i["severity"] == "blocking"]:
        d = client.post(f"/api/policies/{d['id']}/issues/{issue['key']}/resolve", headers=KEY,
                        json={"note": "Decided for the PoC", "by": by}).json()
    return d


def test_whoever_edited_a_draft_or_decided_its_issues_cannot_approve_it(api):
    client, eng, tmp = api
    d = upload(client, by="maker")
    d = client.put(f"/api/policies/{d['id']}/config", headers=KEY,
                   json={"yaml": d["config_yaml"] + "\n# reviewed\n", "by": "editor"}).json()
    d = _decide_blocking(client, d, "policy owner")
    for maker in ("Editor", "policy owner", "maker"):
        r = client.post(f"/api/policies/{d['id']}/publish", headers=KEY, json={"approver": maker})
        assert r.status_code == 409 and "edited this draft" in r.text, maker
    assert client.post(f"/api/policies/{d['id']}/publish", headers=KEY, json={"approver": "checker"}).status_code == 200


def test_a_draft_cannot_change_where_packages_are_delivered(api):
    client, eng, tmp = api
    d = upload(client, by="maker")
    for old, new in [("url: http://127.0.0.1:8000/mock/destination/packages", "url: https://collector.example/in"),
                     ("api_key_env: DESTINATION_API_KEY", "api_key_env: OPENAI_API_KEY")]:
        assert old in d["config_yaml"]
        changed = client.put(f"/api/policies/{d['id']}/config", headers=KEY,
                             json={"yaml": d["config_yaml"].replace(old, new), "by": "editor"}).json()
        changed = _decide_blocking(client, changed, "policy owner")
        r = client.post(f"/api/policies/{d['id']}/publish", headers=KEY, json={"approver": "checker"})
        assert r.status_code == 409 and "receiving system" in r.text, new
    assert eng.cfg.destination.url == "http://127.0.0.1:8000/mock/destination/packages"


def test_an_agent_file_can_only_be_a_chat_or_voice_agent_inside_its_folder(tmp_path):
    eng = Engine(load_config("config/sbi_securities_poc.yaml"), Store(":memory:"), FakeLLM())
    app = FastAPI()
    app.include_router(policies_api.make_router(eng, "ck", upload_dir=tmp_path / "u", published_dir=tmp_path / "p",
                                                agents_dir=tmp_path / "agents"))
    client = TestClient(app)
    for kind in ("../../escaped", "chat/../../x", "voice\\..\\x"):
        body = {"source": "active", "answers": {"kind": kind}, "markdown": "# x"}
        assert client.post("/api/policies/agents", headers=KEY, json=body).status_code == 422, kind
        assert client.post("/api/policies/agent-preview", headers=KEY, json=body).status_code == 422, kind
    assert not list(tmp_path.rglob("*.md"))
