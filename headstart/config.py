from __future__ import annotations

import copy
import logging
import os
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

ROOT = Path(os.environ.get("HEADSTART_HOME") or Path(__file__).resolve().parent.parent)

# Nothing here describes a particular person or profession. Setup (the browser wizard) writes each
# person's titles, areas, pay and target into config/config.yaml; these are only the blanks and the
# machine settings they start from.
DEFAULTS: dict = {
    "app": {"name": "Headstart"},     # shown in the dashboard, pushes and the calendar feed
    # What the person is looking for, in words the AI reads. All optional; blank lines are left out.
    "target": {
        "role": "",                   # short name for the kind of role: "Solutions Engineer", "Staff Nurse"
        "summary": "",                # one sentence: the roles wanted. Blank = built from search.titles.core
        "no_management": False,       # True = individual-contributor roles only
        "levels": [],                 # wanted seniority, from: entry, mid, senior, lead, manager. Blank = any
        "background": "",             # where the person is coming from, in their own words (a career change, say)
        "sectors": [],                # industries, most wanted first
        "interview_themes": "",       # what interviews for this kind of role probe
        "red_flags": "",              # reasons to hesitate that are particular to this kind of role
        "headline_example": "",       # an example resume headline, three areas joined by " · "
        "skill_categories": [],       # group labels for skills on the resume
        "mock_modes": [],             # extra mock-interview modes beyond the standard three: discovery, demo
        "demo_products": "",          # for the portfolio checklist: products the person knows well
    },
    "search": {
        "titles": {
            # Plain phrases, matched on word boundaries against the normalised title.
            "core": [],
            "adjacent": [],
            # Regular expressions. A title matching any of these is dropped.
            "exclude": [
                r"\bintern(ship)?\b", r"\bco-?op\b", r"\bapprentice",
                r"\bfuture\b.*\bopportunit", r"\btalent (pool|community|network)\b",
                r"\bgeneral (application|interest)\b",
            ],
        },
        "remote_us": True,
        "areas": [],                  # [{"name": "Denver area", "match": ["denver", "boulder", "colorado"]}]
        "fresh_hours": 24,            # older than this at first scan → backlog digest, not a push
        "urgent_minutes": 180,        # fresher than this + core title → urgent push
        "backlog_max_age_days": 75,   # older than this at first scan → skipped
        "salary": {
            "floor": None,            # a posted range that tops out below this is not pushed
            "target": None,           # below this is flagged, not dropped
            "ask_low": None,          # the range given when a form asks
            "ask_high": None,
        },
    },
    "scan": {
        "intervals_minutes": {"hot": 3, "normal": 8, "slow": 30},
        "concurrency": 8,
        "timeout_seconds": 25,
        "user_agent": "Mozilla/5.0 (compatible; Headstart/0.2; personal job-search tool)",
        "closed_after_misses": 3,
        "closed_after_hours": 24,       # and this long since the first miss, so a burst of scans cannot close a role
        "workday_search_terms": [],   # what to type into big boards' search boxes; blank = the first core titles
        "page_search_terms": [],      # for careers pages whose address has {q}; blank = the Workday terms
        "page_min_minutes": 20,       # a careers page read by Headstart is never loaded more often than this
    },
    "ai": {
        # Which AI runs the model tasks. Set in Setup → AI connection; see llm.py for the list.
        "engine": "",                 # claude_code | anthropic | openai | gemini | ollama | lmstudio |
                                      # codex_cli | gemini_cli | mock (tests and demos). Blank = none yet
        "api_key": "",                # for anthropic / openai / gemini. Kept in config.yaml (private file)
        "base_url": "",               # local servers, or a gateway. Blank = the provider's own address
        "label": "",                  # what the dashboard calls it; blank = Claude / ChatGPT / Gemini / Local AI
        # The real model behind each tier, for the connected provider. Blank = the provider's default.
        "tiers": {"fast": "", "balanced": "", "strong": ""},
        "prices": {},                 # model → [input, output] US dollars per million tokens, for cost figures
        "daily_spend_limit_usd": 0,   # API keys only: stop AI work for the day past this. 0 = no cap
        "local_context": 16384,       # Ollama: context window to ask for (a career bank plus a posting needs room)
        "claude_bin": "", "codex_bin": "", "gemini_bin": "",   # blank = find the CLI automatically
        "use_env_api_key": False,     # False = a plan login never falls back to an API key in the environment
        # Each task's tier: haiku = fast, sonnet = balanced, opus = strong (or an exact model id).
        "models": {"score": "haiku", "draft": "opus", "verify": "sonnet", "answer": "sonnet",
                   "import": "opus", "gap": "sonnet", "radar": "haiku", "prep": "opus", "stories": "opus",
                   "mock": "sonnet", "followup": "sonnet", "thanks": "sonnet", "intel": "haiku",
                   "glassdoor": "haiku", "negotiate": "opus", "learn": "sonnet", "case": "opus",
                   "discover": "sonnet", "equity": "haiku", "funding": "haiku",
                   "ask": "sonnet", "ask_deep": "opus"},
        "effort": {"score": "low"},   # optional per-task reasoning effort; scoring favours speed
        "auto_draft_backlog": False,  # roles already open at first scan are scored, drafted on request
        "timeout_seconds": 420,
        "workers": 2,
        "daily_call_limit": 250,
        "auto_draft_min_fit": 60,     # core-tier roles at or above this get a packet automatically
        "fresh_draft_min_fit": 50,    # ...and a FRESH core role (found live, under search.fresh_hours old) gets one
                                      # from this score up, so the packet is waiting when you open the push.
                                      # Never below low_fit_below; set it to auto_draft_min_fit to turn this off.
        "low_fit_below": 50,          # under this is filed as low fit; in between waits for your call
        "auto_draft_tiers": ["core"],  # adjacent roles notify only; draft them on request
        "notify_min_fit": 55,         # unclear-location roles need this score before a push
        "verify_with_llm": True,
    },
    "notify": {
        "ntfy": {"server": "https://ntfy.sh", "topic": "", "token": ""},
        "quiet_hours": {"start": "23:00", "end": "06:30", "urgent_breaks_through": True},
        "daily_digest": "08:00",
    },
    # 127.0.0.1: this computer only. Remote access (see security.py) needs a network host, a password and a
    # mode: "tailscale" (supported) or "lan" (home network; also how a pre-0.5 network bind is read).
    "dashboard": {"host": "127.0.0.1", "remote": "", "port": 8765, "public_url": "http://localhost:8765",
                  "password": "",
                  "session_days": 30,          # a sign-in lasts at most this long
                  "idle_days": 14,             # ...and ends sooner if unused this long
                  "totp_secret": "",           # set by `headstart security totp` for a second sign-in step
                  "ssl_certfile": "", "ssl_keyfile": "",   # e.g. from `tailscale cert`
                  # Host names (besides localhost, IP addresses and public_url's host) the dashboard answers to,
                  # e.g. a Tailscale MagicDNS name. Any other name is refused (protection against DNS rebinding).
                  "allowed_hosts": [],
                  # Only these networks may reach the dashboard (home LAN, Tailscale, this Mac).
                  "allowed_networks": ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12",
                                       "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10",
                                       "fd7a:115c:a1e0::/48", "fe80::/10"]},
    "apply": {"browser_channel": "", "upload_format": "pdf", "keep_open_minutes": 45},
    "tracking": {"follow_up_days": 7, "second_follow_up_days": 10, "max_follow_ups": 2, "snooze_days": 3,
                 "ghost_days": 30},
    # Reply Radar: reads (never sends) a mailbox to spot replies to applications.
    "radar": {"enabled": False, "poll_minutes": 15, "lookback_days": 21, "use_ai": True,
              "imap": {"host": "imap.gmail.com", "port": 993, "user": "", "password": "", "folder": "INBOX"}},
    "calendar": {"remind_minutes": 60, "timezone": ""},    # blank = this computer's time zone
    # Company cards. Preferences are shown, never used to filter or score.
    # sectors: the short labels company cards sort into (blank = the AI picks a plain industry word).
    # integrations: products the person knows; cards say whether each company's product works with them.
    "intel": {"auto": True, "recall_max_age_days": 90, "news_max_age_hours": 24,
              "sectors": [], "integrations": [],
              "prefer": {"chat": "", "meetings": "", "laptop": ""}},
    # Optional pages, switched on in Setup → Extras. Off = hidden from the menus and no background lookups.
    "features": {"tools": False, "equity": False, "areas": False, "portfolio": False},
    "today": {"daily_goal": 2, "half_life_hours": 24},
    "analytics": {"weekly_report": "Mon 08:00", "min_sample": 8},
    # auto_tier: True applies tier changes, "dry" only logs what it would change, False turns tuning off.
    # A daily plan with more than max_tier_changes moves, or one that would make more than max_hot_share
    # of the boards hot, is held (nothing written) until you run `headstart tiers --apply --force`.
    "discovery": {"auto_tier": True, "hot_after_matches": 3, "slow_after_days": 120,
                  "max_tier_changes": 3, "max_hot_share": 0.35},
    # Careers pages: companies with no readable job board. recheck_days = how often Headstart looks again
    # for a board or a readable page; look_every_days = how often each one left over is due for your own look.
    # A run that would attach more than max_auto_changes companies at once is held for your OK.
    "careers": {"auto": True, "recheck_days": 7, "look_every_days": 3, "max_auto_changes": 6},
    "portfolio": {"url": "", "demo_url": "", "show_in_letter": True},
    # Equity: SEC data needs no key. Stock prices come from Alpha Vantage (free key from alphavantage.co);
    # without one, type a price in. sec_contact (an email) lets Headstart read Form D amounts from sec.gov.
    "equity": {"alphavantage_key": "", "sec_contact": "", "auto": True, "max_age_days": 30},
    "ops": {"backup_dir": "", "backup_keep": 14, "backup_time": "03:15", "healthcheck_url": "",
            "heartbeat_stale_minutes": 20, "log_max_mb": 20, "scan_log_days": 30},
    "paths": {"profile": "config/profile.yaml", "companies": "config/companies.yaml",
              "answers": "config/answers.yaml", "guidance": "config/guidance.md", "data": "data",
              "areas": "config/areas.yaml", "variants": "config/variants.yaml", "equity": "config/equity.yaml"},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config(dict):
    @property
    def root(self) -> Path:
        return ROOT

    def path(self, key: str) -> Path:
        p = Path(self["paths"][key])
        return p if p.is_absolute() else ROOT / p

    @property
    def data_dir(self) -> Path:
        d = self.path("data")
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def db_path(self) -> Path:
        return self.data_dir / "headstart.db"

    @property
    def config_file(self) -> Path:
        return Path(os.environ.get("HEADSTART_CONFIG") or ROOT / "config" / "config.yaml")


def load_yaml(path: Path, default=None):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or default


def save_yaml(path: Path, data, header: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if header:
            f.write(header.rstrip() + "\n\n")
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True, width=110)
    replace_file(tmp, path)


def replace_file(src: Path, dst: Path, attempts: int = 20) -> None:
    """os.replace with patience: on Windows an antivirus scanner or search indexer can hold the target
    open for a moment, and the replace fails with PermissionError. Retries for up to ~2 seconds."""
    import time
    for i in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.1)


_cache: Config | None = None


def load_config(path: Path | None = None, fresh: bool = False) -> Config:
    global _cache
    if _cache is not None and not fresh and path is None:
        return _cache
    p = path or Path(os.environ.get("HEADSTART_CONFIG") or ROOT / "config" / "config.yaml")
    from .secretbox import unseal
    cfg = Config(_merge(DEFAULTS, unseal(load_yaml(p, {}) or {})))
    if path is None:
        _cache = cfg
    return cfg


def make_config(overrides: dict | None = None) -> Config:
    """A Config built from defaults plus overrides, without touching disk (tests, demos)."""
    return Config(_merge(DEFAULTS, overrides or {}))


def load_profile(cfg: Config) -> dict:
    return load_yaml(cfg.path("profile"), {}) or {}


class ConfigGuard(ValueError):
    """A config write was refused because it failed a sanity bound. Nothing was written."""


def _profile_ids(profile: dict) -> set[str]:
    ids: set[str] = set()
    for kind in ("positioning", "experiences", "education", "skills", "extras", "confirmed_facts"):
        for item in (profile or {}).get(kind) or []:
            if isinstance(item, dict):
                ids.update(i for i in [item.get("id")] + [b.get("id") for b in item.get("bullets") or []] if i)
    return ids


def save_profile(cfg: Config, profile: dict, allow_shrink: bool = False) -> None:
    """Write the career bank. Sanity bound: a save may add entries but never drop one that packets may
    already cite; only a deliberate rebuild (`profile import`, which keeps a .bak) passes allow_shrink."""
    if not allow_shrink:
        lost = _profile_ids(load_profile(cfg)) - _profile_ids(profile)
        if lost:
            raise ConfigGuard(f"refusing to save the career bank: it would drop {len(lost)} entr"
                              f"{'y' if len(lost) == 1 else 'ies'} ({', '.join(sorted(lost)[:5])})")
    save_yaml(cfg.path("profile"), profile, header=PROFILE_HEADER)


def load_answers(cfg: Config) -> dict:
    return load_yaml(cfg.path("answers"), {}) or {}


def load_guidance(cfg: Config) -> str:
    p = cfg.path("guidance")
    return p.read_text(encoding="utf-8").strip() if p.exists() else ""


def append_guidance(cfg: Config, note: str) -> None:
    p = cfg.path("guidance")
    text = p.read_text(encoding="utf-8") if p.exists() else "# Writing guidance\n"
    if "## Notes saved from reviews" not in text:
        text = text.rstrip() + "\n\n## Notes saved from reviews\n"
    p.write_text(text.rstrip() + f"\n- {note.strip()}\n", encoding="utf-8")


def load_areas(cfg: Config) -> dict:
    return load_yaml(cfg.path("areas"), {}) or {}


def load_variants(cfg: Config) -> dict:
    return (load_yaml(cfg.path("variants"), {}) or {}).get("variants") or {}


# Settings changed from the dashboard (for example a fit threshold accepted on Insights) are
# kept in the database, not written into config.yaml, so its comments and secrets stay untouched.
OVERRIDABLE = ("ai.auto_draft_min_fit", "ai.low_fit_below", "ai.notify_min_fit", "today.daily_goal")
# Sanity bounds (inclusive) for each of them. A threshold outside these ranges would draft everything
# or nothing; that is a mistake, not a preference.
OVERRIDE_BOUNDS = {"ai.auto_draft_min_fit": (45, 85), "ai.low_fit_below": (30, 70),
                   "ai.notify_min_fit": (30, 85), "today.daily_goal": (1, 15)}


def apply_overrides(cfg: Config) -> Config:
    from . import db
    for dotted, value in (db.kv_get("cfg_overrides") or {}).items():
        if dotted not in OVERRIDABLE:
            continue
        try:                      # a stored value from before the bounds existed is ignored, not applied
            check_override(cfg, dotted, value)
        except ConfigGuard as e:
            log.warning("ignoring stored setting: %s", e)
            continue
        section, key = dotted.split(".", 1)
        cfg.setdefault(section, {})[key] = value
    return cfg


def check_override(cfg: Config, dotted: str, value) -> dict:
    """Validate a setting change without writing it. Returns {"setting", "from", "to"}.
    KeyError: not on the allow-list. ConfigGuard: not a whole number, out of bounds, or it would put
    the low-fit line above the auto-draft line."""
    if dotted not in OVERRIDABLE:
        raise KeyError(dotted)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigGuard(f"{dotted} must be a whole number, not {value!r}")
    lo, hi = OVERRIDE_BOUNDS[dotted]
    if not lo <= value <= hi:
        raise ConfigGuard(f"{dotted} = {value} is outside the allowed range {lo}-{hi}")
    section, key = dotted.split(".", 1)
    after = {**cfg.get("ai", {}), **({key: value} if section == "ai" else {})}
    if after.get("low_fit_below", 0) > after.get("auto_draft_min_fit", 100):
        raise ConfigGuard(f"{dotted} = {value} would put low_fit_below ({after['low_fit_below']}) above "
                          f"auto_draft_min_fit ({after['auto_draft_min_fit']})")
    return {"setting": dotted, "from": cfg.get(section, {}).get(key), "to": value}


def set_override(cfg: Config, dotted: str, value, dry_run: bool = False) -> dict:
    """Change an allow-listed setting (kept in the database). dry_run validates and reports only."""
    from . import db
    plan = check_override(cfg, dotted, value)
    if dry_run:
        return {**plan, "dry_run": True}
    over = db.kv_get("cfg_overrides") or {}
    over[dotted] = value
    db.kv_set("cfg_overrides", over)
    section, key = dotted.split(".", 1)
    cfg.setdefault(section, {})[key] = value
    return plan


def set_config_line(path: Path, section: str, key: str, value: str) -> None:
    """Set `section.key` in a YAML file by editing text, so comments and order survive."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    import re as _re
    line = f"  {key}: {yaml.safe_dump(value, default_flow_style=True).strip().removesuffix('...').strip()}"
    try:
        start = next(i for i, l in enumerate(lines) if _re.match(rf"^{section}:\s*(#.*)?$", l))
    except StopIteration:
        lines += ["", f"{section}:", line]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith((" ", "#"))),
                   len(lines))
        hit = next((i for i in range(start + 1, end) if _re.match(rf"^  {key}:", lines[i])), None)
        if hit is None:
            lines.insert(start + 1, line)
        else:
            lines[hit] = line
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def load_companies(cfg: Config) -> list[dict]:
    data = load_yaml(cfg.path("companies"), {}) or {}
    return data.get("companies", []) or []


TIERS = ("hot", "normal", "slow")


def search_terms(cfg: Config) -> list[str]:
    """What to type into a big job board's search box: scan.workday_search_terms, else the first core titles."""
    own = [t for t in cfg["scan"].get("workday_search_terms") or [] if str(t).strip()]
    return own or [t for t in (cfg["search"]["titles"].get("core") or [])[:3] if str(t).strip()]


def local_timezone() -> str:
    """This computer's time zone as an IANA name ("America/Denver"), or "UTC" when it cannot be told."""
    import os as _os
    tz = _os.environ.get("TZ") or ""
    if "/" in tz:
        return tz.lstrip(":")
    try:
        target = _os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    try:
        from datetime import datetime
        key = getattr(datetime.now().astimezone().tzinfo, "key", None)
        if key:
            return key
    except Exception:
        pass
    return "UTC"


def timezone_name(cfg: Config) -> str:
    return str((cfg.get("calendar") or {}).get("timezone") or "").strip() or local_timezone()


def save_companies(cfg: Config, companies: list[dict], allow_shrink: bool = False) -> None:
    """Write the watch list. Sanity bounds: every entry has a name and a known tier, and one save
    never drops more than a tenth of an established list (a failed read must not wipe the boards)."""
    for c in companies:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            raise ConfigGuard("refusing to save companies.yaml: an entry has no name")
        if c.get("tier") not in (None, *TIERS):
            raise ConfigGuard(f"refusing to save companies.yaml: {c['name']} has unknown tier {c.get('tier')!r}")
    before = len(load_companies(cfg))
    if not allow_shrink and before >= 10 and len(companies) < before * 0.9:
        raise ConfigGuard(f"refusing to save companies.yaml: {before} companies would become {len(companies)}")
    save_yaml(cfg.path("companies"), {"companies": companies}, header=COMPANIES_HEADER)


COMPANIES_HEADER = """\
# Companies Headstart watches.
#   tier: hot (every 3 min) | normal (8 min) | slow (30 min)
#   source + board: the job board, verified against the live API.
# Entries without source/board are unresolved: `headstart companies resolve` retries them.
# Add one with `headstart companies add "Name" --domain example.com` or from the dashboard."""

PROFILE_HEADER = """\
# Career bank: the only source of facts for resumes and cover letters.
# Every entry has an id; drafts must cite these ids, and the truth checks compare
# each drafted sentence (and every number in it) against the entries it cites.
# Edit freely. Keep ids stable once packets exist."""
