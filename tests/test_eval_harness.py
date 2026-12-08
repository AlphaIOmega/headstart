"""The 0.5 evaluation harness (tools/eval_v05.py) keeps running, and the deterministic fact-check keeps its
measured catch rate on the labeled corpus without false alarms."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("eval_v05", ROOT / "tools" / "eval_v05.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_deterministic_check_on_the_labeled_corpus():
    out = load().run("none")
    d = out["deterministic_check"]
    assert out["corpus"]["lines"] == 18 and d["flagged_by_mistake"] == 0 and d["caught"] >= 6


def test_the_ai_paths_run_with_the_canned_engine():
    out = load().run("mock")
    assert {r["purpose"] for r in out["by_purpose"]} == {"score", "verify"}
    assert out["missed_required_qualifications"]["of"] == 14


def test_an_acronym_joined_to_a_word_counts_as_borrowed_from_the_posting():
    from headstart import truth
    terms = truth._borrowed_terms("PMP-certified lead.", "Preferred: PMP certification.", set(), set())
    assert terms == ["PMP"]
    assert truth._borrowed_terms("Jamf-managed fleet.", "Jamf experience", {"jamf"}, set()) == []
