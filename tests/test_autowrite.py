"""Every job that writes config with a machine-chosen value: dry run writes nothing, and a sanity
bound stops a plan that is too large to be right (the first live tier-tuning run promoted 21 boards)."""
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from conftest import pushes
from headstart import analytics, db, discovery, gaps, periodic
from headstart.config import (OVERRIDABLE, OVERRIDE_BOUNDS, ConfigGuard, apply_overrides, load_companies,
                              load_profile, save_companies, save_profile, set_override)
from headstart.util import now_iso
from headstart.web.app import make_app


def _boards(cfg, n, matches=3, tier="normal"):
    """n watched boards, each with `matches` real (title + location, post-baseline) roles."""
    save_companies(cfg, [{"name": f"Co{i}", "source": "greenhouse", "board": f"b{i}", "tier": tier} for i in range(n)])
    for i in range(n):
        db.insert("boards", {"key": f"greenhouse:b{i}", "company": f"Co{i}", "source": "greenhouse",
                             "board": f"b{i}", "tier": tier, "baseline_done": 1})
        for j in range(matches):
            db.insert("jobs", {"uid": f"b{i}-{j}", "source": "greenhouse", "board": f"b{i}", "company": f"Co{i}",
                               "title": "Solutions Engineer", "tier": "core", "first_seen_at": now_iso(),
                               "status": "new"})


def _tiers(cfg):
    return [c["tier"] for c in load_companies(cfg)]


# ---- tier tuning (the only writer with no human tap) ----------------------------------------------

def test_tier_dry_run_reports_and_writes_nothing(cfg):
    _boards(cfg, 12, matches=0)
    for j in range(3):
        db.insert("jobs", {"uid": f"hot{j}", "source": "greenhouse", "board": "b0", "company": "Co0",
                           "title": "SE", "tier": "core", "first_seen_at": now_iso(), "status": "new"})
    before = cfg.path("companies").read_text()
    assert discovery.tune_tiers(cfg, dry_run=True) == []
    assert cfg.path("companies").read_text() == before and not db.kv_get("tier_log")
    plan = discovery.plan_tiers(cfg)
    text = "\n".join(discovery.tier_plan_text(plan))
    assert "Co0: normal -> hot" in text and "1 change(s)" in text and not plan["held"]
    assert [c["to"] for c in discovery.tune_tiers(cfg)] == ["hot"]       # the real run then applies exactly that
    assert _tiers(cfg).count("hot") == 1 and len(db.kv_get("tier_log")) == 1


def test_auto_tier_dry_setting_never_writes(cfg):
    _boards(cfg, 12, matches=0)
    db.x("UPDATE jobs SET status='new'")
    for j in range(3):
        db.insert("jobs", {"uid": f"hot{j}", "source": "greenhouse", "board": "b0", "company": "Co0",
                           "title": "SE", "tier": "core", "first_seen_at": now_iso(), "status": "new"})
    cfg["discovery"]["auto_tier"] = "dry"
    assert discovery.tune_tiers(cfg) == [] and "hot" not in _tiers(cfg)
    cfg["discovery"]["auto_tier"] = False
    assert discovery.tune_tiers(cfg) == [] and "hot" not in _tiers(cfg)


def test_the_21_board_run_is_held_not_written(cfg):
    _boards(cfg, 21)                                   # what the first live run looked like
    before = cfg.path("companies").read_text()
    assert discovery.tune_tiers(cfg) == []
    assert cfg.path("companies").read_text() == before and "hot" not in _tiers(cfg)
    held = db.kv_get("tier_held")
    assert held and len(held["changes"]) == 21 and "limit is 3" in held["why"]
    assert not db.kv_get("tier_log")
    assert len(pushes("alert")) == 1
    discovery.tune_tiers(cfg)                          # the next day's run does not nag again
    assert len(pushes("alert")) == 1
    assert "HELD" in "\n".join(discovery.tier_plan_text(discovery.plan_tiers(cfg)))


def test_held_plan_applies_only_with_force(cfg):
    _boards(cfg, 21)
    assert discovery.tune_tiers(cfg) == []
    assert len(discovery.tune_tiers(cfg, force=True)) == 21 and _tiers(cfg).count("hot") == 21
    assert db.kv_get("tier_held") is None


def test_hot_share_bound(cfg):
    _boards(cfg, 10, matches=0)
    comps = load_companies(cfg)
    for c in comps[:3]:
        c["tier"] = "hot"                              # 3 of 10 already hot; the cap is 35%
    save_companies(cfg, comps)
    for j in range(3):
        db.insert("jobs", {"uid": f"x{j}", "source": "greenhouse", "board": "b9", "company": "Co9",
                           "title": "SE", "tier": "core", "first_seen_at": now_iso(), "status": "new"})
    plan = discovery.plan_tiers(cfg)
    assert len(plan["changes"]) == 1 and "would be hot" in plan["held"]
    assert discovery.tune_tiers(cfg) == [] and _tiers(cfg).count("hot") == 3


def test_tier_locked_and_filtered_roles_are_left_alone(cfg):
    _boards(cfg, 2)
    comps = load_companies(cfg)
    comps[0]["tier_locked"] = True
    save_companies(cfg, comps)
    db.x("UPDATE jobs SET status='filtered' WHERE board='b1'")
    assert discovery.plan_tiers(cfg)["changes"] == []


def test_periodic_tier_job_respects_the_hold(cfg):
    _boards(cfg, 21)
    assert "tiers" in periodic.tick(cfg)
    assert "hot" not in _tiers(cfg) and db.kv_get("tier_held")


def test_tiers_command_is_a_dry_run_by_default(cfg, monkeypatch):
    from headstart import cli
    _boards(cfg, 21)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    r = CliRunner().invoke(cli.main, ["tiers"])
    assert r.exit_code == 0 and "Dry run: nothing written" in r.output and "HELD" in r.output
    assert "hot" not in _tiers(cfg)
    r = CliRunner().invoke(cli.main, ["tiers", "--apply"])
    assert r.exit_code != 0 and "hot" not in _tiers(cfg)
    r = CliRunner().invoke(cli.main, ["tiers", "--apply", "--force"])
    assert r.exit_code == 0 and _tiers(cfg).count("hot") == 21


# ---- the shared writers ---------------------------------------------------------------------------

def test_companies_file_cannot_be_wiped_or_corrupted(cfg):
    _boards(cfg, 20, matches=0)
    with pytest.raises(ConfigGuard):
        save_companies(cfg, [])
    with pytest.raises(ConfigGuard):
        save_companies(cfg, load_companies(cfg)[:10])
    with pytest.raises(ConfigGuard):
        save_companies(cfg, load_companies(cfg) + [{"tier": "hot"}])
    with pytest.raises(ConfigGuard):
        save_companies(cfg, load_companies(cfg) + [{"name": "X", "tier": "blazing"}])
    assert len(load_companies(cfg)) == 20
    save_companies(cfg, load_companies(cfg)[:19])              # removing one company is normal
    save_companies(cfg, load_companies(cfg)[:5], allow_shrink=True)
    assert len(load_companies(cfg)) == 5


def test_career_bank_cannot_lose_entries(cfg):
    p = load_profile(cfg)
    p["experiences"][0]["bullets"].pop()
    with pytest.raises(ConfigGuard) as e:
        save_profile(cfg, p)
    assert "hosp-rfp" in str(e.value)
    assert len(load_profile(cfg)["experiences"][0]["bullets"]) == 3
    save_profile(cfg, p, allow_shrink=True)
    assert len(load_profile(cfg)["experiences"][0]["bullets"]) == 2


# ---- threshold changes accepted from Insights -----------------------------------------------------

def test_every_overridable_setting_has_bounds():
    assert set(OVERRIDE_BOUNDS) == set(OVERRIDABLE)


def test_threshold_dry_run_and_bounds(cfg):
    plan = analytics.accept(cfg, "ai.auto_draft_min_fit", 50, dry_run=True)
    assert plan == {"setting": "ai.auto_draft_min_fit", "from": 60, "to": 50, "dry_run": True}
    assert cfg["ai"]["auto_draft_min_fit"] == 60 and not db.kv_get("cfg_overrides")
    for setting, bad in (("ai.auto_draft_min_fit", 0), ("ai.auto_draft_min_fit", 100), ("ai.low_fit_below", 5),
                         ("today.daily_goal", 500), ("ai.auto_draft_min_fit", "50"), ("ai.auto_draft_min_fit", True)):
        with pytest.raises(ConfigGuard):
            analytics.accept(cfg, setting, bad)
    with pytest.raises(ConfigGuard):                   # low-fit line above the auto-draft line
        analytics.accept(cfg, "ai.low_fit_below", 65)
    with pytest.raises(KeyError):
        analytics.accept(cfg, "dashboard.password", 1)
    assert not db.kv_get("cfg_overrides") and cfg["ai"]["auto_draft_min_fit"] == 60
    assert analytics.accept(cfg, "ai.auto_draft_min_fit", 55)["from"] == 60
    assert cfg["ai"]["auto_draft_min_fit"] == 55


def test_stored_out_of_bounds_override_is_ignored(cfg):
    db.kv_set("cfg_overrides", {"ai.auto_draft_min_fit": 0, "today.daily_goal": 3})
    apply_overrides(cfg)
    assert cfg["ai"]["auto_draft_min_fit"] == 60 and cfg["today"]["daily_goal"] == 3


def test_insights_route_refuses_out_of_bounds(cfg):
    web = TestClient(make_app(cfg))
    r = web.post("/insights/accept", data={"setting": "ai.auto_draft_min_fit", "value": "0"}, follow_redirects=False)
    assert r.status_code in (302, 303) and cfg["ai"]["auto_draft_min_fit"] == 60
    assert not db.kv_get("cfg_overrides")
    set_override(cfg, "ai.auto_draft_min_fit", 50)
    assert cfg["ai"]["auto_draft_min_fit"] == 50


# ---- accepted suggestions (board moves, new companies) --------------------------------------------

def _suggestion(**kw):
    return db.insert("suggestions", {"kind": "board_move", "company": "Co0", "domain": "", "sector": "",
                                     "reason": "moved", "created_at": now_iso(), **kw})


def test_board_move_dry_run_and_bounds(cfg):
    _boards(cfg, 2, matches=0)
    sid = _suggestion(payload={"source": "lever", "board": "co0"})
    msg = discovery.accept(sid, cfg, dry_run=True)
    assert msg.startswith("Dry run, nothing written") and "lever" in msg and "greenhouse:b0" in msg
    assert load_companies(cfg)[0]["source"] == "greenhouse"
    assert db.q1("SELECT status FROM suggestions WHERE id=?", (sid,))["status"] == "open"
    for payload in ({"source": "myspace", "board": "co0"}, {"source": "lever", "board": ""}, {}):
        with pytest.raises(ConfigGuard):
            discovery.accept(_suggestion(company="Co1", payload=payload), cfg)
    with pytest.raises(ConfigGuard):                   # names no watched company
        discovery.accept(_suggestion(company="Nobody", payload={"source": "lever", "board": "x"}), cfg)
    assert [c["source"] for c in load_companies(cfg)] == ["greenhouse", "greenhouse"]
    discovery.accept(sid, cfg)
    assert load_companies(cfg)[0]["source"] == "lever" and load_companies(cfg)[0]["board"] == "co0"


def test_company_suggestion_cannot_add_a_duplicate(cfg):
    _boards(cfg, 1, matches=0)
    sid = _suggestion(kind="company", company="co0")
    with pytest.raises(ConfigGuard):
        discovery.accept(sid, cfg)
    assert len(load_companies(cfg)) == 1


# ---- gap interview lines saved to the career bank -------------------------------------------------

def test_gap_save_dry_run_and_line_limit(cfg):
    before = cfg.path("profile").read_text()
    out = gaps.save("Salesforce", [{"text": "Wrote RFP documentation for a CRM purchase.", "experience_id": "hosp"}],
                    cfg, force=True, dry_run=True)
    assert out["would_save"][0]["under"] == "hosp" and out["would_save"][0]["id"].startswith("hosp-")
    assert cfg.path("profile").read_text() == before
    with pytest.raises(ValueError):
        gaps.save("Salesforce", [{"text": f"Line {i}."} for i in range(gaps.MAX_LINES_PER_SAVE + 1)], cfg, force=True)
    assert cfg.path("profile").read_text() == before
