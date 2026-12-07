"""Rule matcher: no network, no database, no model."""
import pytest

from headstart.config import make_config
from headstart.match import Match, match, parse_pay, pay_check, refine

cfg = make_config()


@pytest.mark.parametrize("title,tier", [
    ("Solutions Engineer", "core"), ("Senior Solutions Engineers", "core"), ("Sales Engineer III", "core"),
    ("Pre-Sales Solutions Consultant", "core"), ("Presales Solutions Architect", "core"),
    ("Solutions Engineer, Internal Tools", "core"),
    ("Technical Account Manager", "adjacent"), ("Implementation Consultant", "adjacent"),
    ("Solutions Engineer Intern", "excluded"), ("Director of Solutions Engineering", "excluded"),
    ("Manager, Solutions Engineering", "excluded"), ("Solutions Engineering Manager", "excluded"),
    ("Principal Solutions Architect", "excluded"), ("Software Engineer", "excluded"),
    ("Future Sales Engineer Opportunities", "excluded"),
    ("Product Manager", "none"), ("Account Executive", "none"),
])
def test_title_tiers(title, tier):
    assert match(title, "Remote - US", cfg).tier == tier


@pytest.mark.parametrize("location,verdict", [
    ("Remote - US", "yes"), ("Remote (United States)", "yes"), ("US-REMOTE", "yes"), ("-REMOTE, USA-", "yes"),
    ("Remote U.S.", "yes"), ("Remote-NAMER", "yes"), ("Remote (United States | Canada)", "yes"),
    ("San Francisco, CA, OR Anywhere in the Continental U.S.", "yes"),
    ("Denver, CO", "yes"), ("Hybrid - Denver, CO", "yes"), ("Raleigh, NC", "yes"), ("Cary, NC, USA", "yes"),
    ("Round Rock, TX", "yes"), ("Austin, Texas, United States", "yes"),
    ("New York City; Remote - Colorado", "yes"),
    ("Remote", "maybe"), ("United States", "maybe"), ("US", "maybe"), ("Remote - California", "maybe"),
    ("Remote  (IL)", "maybe"), ("Offsite - USA - CA - Southern", "maybe"), ("2 Locations", "maybe"),
    ("Vancouver", "maybe"), (None, "maybe"), ("Remote - San Jose, United States", "maybe"),
    ("San Francisco, CA", "elsewhere"), ("New York, NY", "elsewhere"),
    ("Dublin, OH", "elsewhere"),
    ("Vancouver, BC", "no"), ("Vancouver, British Columbia", "no"), ("Remote - Canada", "no"),
    ("Toronto, ON, CA", "no"), ("London, UK", "no"), ("Remote - EMEA", "no"), ("Munich, DE", "no"),
    ("Bengaluru, India", "no"),
])
def test_location_verdicts(location, verdict):
    assert match("Solutions Engineer", location, cfg).loc == verdict, location



def test_a_same_named_city_in_another_state_is_not_home():
    """Portland, Oregon in an area's list must not claim Portland, Maine (the code has a rule for it)."""
    c = make_config({"search": {"areas": [{"name": "Oregon", "match": ["portland", "oregon"]}]}})
    assert match("Solutions Engineer", "Portland, OR", c).loc == "yes"
    assert match("Solutions Engineer", "Portland, ME", c).loc == "elsewhere"


def test_board_flags_are_used():
    assert match("Solutions Engineer", "United States", cfg, workplace="remote", country="United States").loc == "yes"
    assert match("Solutions Engineer", "Remote", cfg, country="Hungary").loc == "no"
    assert match("Solutions Engineer", "Phoenix, AZ", cfg, remote=True, country="US").loc == "maybe"


def test_foreign_territory_in_title():
    assert match("Solutions Engineer, EMEA", "Remote", cfg).loc == "no"
    assert match("Solutions Engineer - German Speaking", "Remote", cfg).loc == "no"
    assert match("Customer Engineer - LATAM", "Remote, US", cfg).loc == "maybe"


def test_actions():
    assert match("Solutions Engineer", "Remote - US", cfg).action == "push"
    assert match("Solutions Engineer", "United States", cfg).action == "check"
    assert match("Solutions Engineer", "Chicago, IL", cfg).action == "check"
    assert match("Solutions Engineer", "London, UK", cfg).action == "drop"
    assert match("Product Manager", "Remote - US", cfg).action == "drop"


def test_description_settles_a_maybe():
    m = match("Solutions Engineer", "United States", cfg)
    assert refine(m, "This is a remote position open anywhere in the United States. 401(k) match.", cfg).loc == "yes"
    assert refine(m, "You will sell our product.", cfg).loc == "maybe"
    bare = match("Solutions Engineer", "Remote", cfg)
    assert refine(bare, "Salary $120,000 - $150,000. We are an equal opportunity employer.", cfg).loc == "yes"


def test_description_rescues_or_drops_elsewhere():
    m = match("Solutions Engineer", "Chicago, IL", cfg)
    assert refine(m, "This role is fully remote within the US.", cfg).loc == "maybe"
    assert refine(m, "Hybrid: in the office 3 days per week.", cfg).loc == "no"
    assert refine(m, "Great team.", cfg).loc == "no"


def test_pay():
    assert parse_pay("The base salary range is $120,000 - $150,000 plus equity.") == (120000, 150000)
    assert parse_pay("$90k to $130k OTE; in NYC $105,000–$145,000") == (90000, 145000)
    assert parse_pay("We raised $50 million.") == (None, None)
    assert pay_check(72000, 84000, cfg) == "below_floor"
    assert pay_check(80000, 92000, cfg) == "below_target"
    assert pay_check(120000, 150000, cfg) == "ok"
    assert pay_check(None, None, cfg) == "unknown"
