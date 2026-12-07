import copy
import os
import stat

import pytest
import yaml

from headstart import config as _config
from headstart import db
from headstart.config import make_config

from se_preset import SE_PRESET

os.environ["HEADSTART_NO_PRICE_FETCH"] = "1"          # never download the public price list during tests

# The suite was written against one example search (see se_preset.py); the code itself ships blank.
NEUTRAL_DEFAULTS = copy.deepcopy(_config.DEFAULTS)
_config.DEFAULTS = _config._merge(_config.DEFAULTS, SE_PRESET)

PROFILE = {
    "identity": {"name": "Pat Example", "email": "pat@example.com", "phone": "(555) 010-0100",
                 "location": "Denver, CO", "linkedin": "linkedin.com/in/patexample"},
    "positioning": [
        {"id": "pos-years", "text": "5+ years administering enterprise SaaS platforms for a 12,000-employee health network."},
        {"id": "pos-customer", "text": "Has bought and rolled out enterprise software but never sold it."},
    ],
    "experiences": [
        {"id": "hosp", "employer": "Regional Health Network", "title": "Clinical Systems Analyst", "location": "Denver, CO",
         "start": "2023-01", "end": None, "bullets": [
             {"id": "hosp-discovery", "text": "Run requirements interviews with clinics for platforms serving 12,000+ staff."},
             {"id": "hosp-audit", "text": "Built Python checks for roughly 40 SSO integrations using the Okta REST API."},
             {"id": "hosp-rfp", "text": "Write the requirements for clinical software purchases."},
         ]},
        {"id": "race", "employer": "City Marathon", "title": "Volunteer Operations Lead", "location": "Denver, CO",
         "start": "2024-04", "end": "2025-04", "bullets": [
             {"id": "race-budget", "text": "Ran a $60K operating budget for a race with 900+ runners."},
         ]},
    ],
    "education": [{"id": "edu-bs", "institution": "Example College", "degree": "B.S.", "field": "Health Informatics",
                   "date": "May 2019"}],
    "skills": [{"id": "sk-okta", "name": "Okta", "category": "platforms"},
               {"id": "sk-python", "name": "Python Scripting", "category": "technical"},
               {"id": "sk-rest", "name": "REST APIs", "category": "technical"}],
    "never_claim": ["Ever having the Solutions Engineer job title"],
    "never_phrases": ["exceeded quota"],
}


@pytest.fixture(autouse=True)
def _no_real_settings(tmp_path, monkeypatch):
    """No test may read or write the real config/config.yaml: every test gets its own settings file."""
    monkeypatch.setenv("HEADSTART_CONFIG", str(tmp_path / "config" / "config.yaml"))
    monkeypatch.setattr(_config, "_cache", None)
    # Starlette's TestClient sends "Host: testserver"; real clients never use that name.
    monkeypatch.setitem(_config.DEFAULTS["dashboard"], "allowed_hosts", ["testserver"])


@pytest.fixture()
def cfg(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "profile.yaml").write_text(yaml.safe_dump(PROFILE, sort_keys=False))
    (tmp_path / "config" / "answers.yaml").write_text(yaml.safe_dump({
        "work_authorization": "Yes - authorized to work in the US for any employer",
        "sponsorship_required": "No", "salary_expectations": "Open to a fair range for the role",
        "earliest_start_date": "", "how_did_you_hear": "A friend at the company"}))
    (tmp_path / "config" / "guidance.md").write_text("")
    (tmp_path / "config" / "companies.yaml").write_text("companies: []\n")
    (tmp_path / "config" / "equity.yaml").write_text("target_payout: 1500000\n")     # the made-up person's figure
    c = make_config({
        "ai": {"engine": "mock"},
        "paths": {"profile": str(tmp_path / "config/profile.yaml"), "answers": str(tmp_path / "config/answers.yaml"),
                  "guidance": str(tmp_path / "config/guidance.md"), "companies": str(tmp_path / "config/companies.yaml"),
                  "areas": str(tmp_path / "config/areas.yaml"), "variants": str(tmp_path / "config/variants.yaml"),
                  "equity": str(tmp_path / "config/equity.yaml"), "data": str(tmp_path / "data")},
    })
    db.init(c.db_path)
    return c


@pytest.fixture()
def profile():
    return PROFILE


@pytest.fixture()
def neutral(monkeypatch):
    """Headstart as a new person gets it: no titles, no areas, no pay, no AI connected."""
    monkeypatch.setattr(_config, "DEFAULTS", copy.deepcopy(NEUTRAL_DEFAULTS))
    _config.DEFAULTS["dashboard"]["allowed_hosts"] = ["testserver"]     # see _no_real_settings


def pushes(kind=None):
    rows = db.q("SELECT * FROM notifications ORDER BY id")
    return [r for r in rows if kind is None or r["kind"] == kind]


def private_file(path) -> bool:
    """Readable by its owner only. Windows has no Unix mode bits (Python reports 0o666 for any writable
    file); there the data folder's per-user ACL under %LOCALAPPDATA% does this job."""
    return os.name == "nt" or stat.S_IMODE(os.stat(path).st_mode) == 0o600
