"""Rule-based matching: no AI, runs in microseconds, decides who gets an instant push.

Location verdicts
    yes        remote in the US, or in one of the configured areas → push immediately
    maybe      unclear from the location line (bare "Remote", bare "United States",
               "Remote - California") → read the description, then let scoring decide
    elsewhere  a specific place outside the configured areas → only kept if the
               description says the role is remote
    no         outside the US → dropped
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Config

US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN",
    "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}
_ABBR = set(US_STATES.values())
_STATE_NAME = re.compile(r"\b(" + "|".join(sorted(US_STATES, key=len, reverse=True)) + r")\b")
# An upper-case pair counts as a state only where a state would sit: before a comma, a
# dash, a closing bracket or the end. That keeps "CA, OR Anywhere" from reading as Oregon.
_STATE_ABBR = re.compile(r"(?:^|[\s,(/–-])([A-Z]{2})(?=\s*(?:$|[,);/]|-|–|\d{5}))")
# Foreign place names that also exist in the US, with the state that makes them American.
_US_TWINS = {("dublin", "OH"), ("dublin", "CA"), ("manchester", "NH"), ("melbourne", "FL"),
             ("paris", "TX"), ("vienna", "VA"), ("cambridge", "MA"), ("london", "KY"),
             ("ontario", "CA"), ("santiago", "CA"), ("wales", "WI")}
_FILLER = re.compile(
    r"\b(remote|work from home|wfh|telecommut\w*|virtual|distributed|anywhere|home[- ]based|offsite|"
    r"united states( of america)?|usa|us|america|nationwide|conus|north america|namer|amer|americas|"
    r"the|in|within|of|only|based|eligible|continental|hybrid|office|region|area|time ?zone|"
    r"east|west|central|coast|northeast|southeast|northwest|southwest|midwest|south|north)\b")

_FOREIGN_WORDS = [
    "canada", "british columbia", "ontario", "quebec", "québec", "alberta", "manitoba",
    "nova scotia", "toronto", "montreal", "montréal", "ottawa", "calgary", "edmonton", "winnipeg",
    "united kingdom", "uk", "england", "scotland", "wales", "london", "manchester", "edinburgh",
    "ireland", "dublin", "cork", "emea", "europe", "european union", "eu", "eea", "germany",
    "berlin", "munich", "hamburg", "france", "paris", "netherlands", "amsterdam", "spain",
    "madrid", "barcelona", "portugal", "lisbon", "italy", "milan", "poland", "warsaw", "krakow",
    "sweden", "stockholm", "denmark", "copenhagen", "norway", "oslo", "finland", "helsinki",
    "switzerland", "zurich", "austria", "vienna", "belgium", "brussels", "israel", "tel aviv",
    "india", "bangalore", "bengaluru", "hyderabad", "pune", "mumbai", "delhi", "gurgaon",
    "gurugram", "chennai", "noida", "singapore", "japan", "tokyo", "korea", "seoul", "china",
    "shanghai", "beijing", "hong kong", "taiwan", "australia", "sydney", "melbourne", "brisbane",
    "new zealand", "auckland", "apac", "apj", "latam", "latin america", "brazil", "sao paulo",
    "são paulo", "mexico", "mexico city", "argentina", "buenos aires", "colombia", "bogota",
    "bogotá", "chile", "santiago", "costa rica", "philippines", "manila", "uae", "dubai",
    "saudi arabia", "south africa", "cape town", "johannesburg", "romania", "bucharest",
    "bulgaria", "sofia", "serbia", "belgrade", "ukraine", "czech", "prague", "hungary",
    "budapest", "estonia", "lithuania", "latvia", "turkey", "istanbul", "egypt", "nigeria",
    "kenya", "vietnam", "thailand", "indonesia", "malaysia", "anz", "dach", "nordics", "benelux",
    "uki", "mena",
]
_FOREIGN = re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(_FOREIGN_WORDS, key=len, reverse=True)) + r")\b")
_CA_PROVINCE = re.compile(r",\s*(BC|ON|QC|AB|MB|SK|NS|NB|NL|PE)\b")
_US = re.compile(r"\b(united states( of america)?|usa|us|america|nationwide|conus|stateside)\b")
_NORTH_AMERICA = re.compile(r"\b(north america|namer|amer|americas)\b")
_REMOTE = re.compile(r"\b(remote|work from home|wfh|telecommut\w*|virtual|distributed|anywhere|home[- ]based|offsite)\b")
_ONLY_US = re.compile(r"^(the )?(united states( of america)?|usa|us|nationwide)$")

_TITLE_FOREIGN = re.compile(
    r"\b(emea|apac|apj|latam|dach|anz|uki|benelux|nordics|mena|europe|uk|ireland|germany|france|"
    r"spain|italy|netherlands|canada|india|japan|korea|china|australia|singapore|brazil|mexico|"
    r"israel|poland|sweden|middle east)\b"
    r"|\b(dutch|german|french|japanese|korean|italian|portuguese|mandarin|arabic|hebrew|polish|"
    r"turkish|nordic)[- ](speaking|speaker)\b")

_US_COUNTRY = {"us", "usa", "united states", "united states of america", "u.s.", "u.s.a."}


@dataclass
class Match:
    tier: str                 # core | adjacent | excluded | none
    loc: str                  # yes | maybe | elsewhere | no
    area: str | None = None
    kind: str = ""            # why a "maybe" is a maybe
    reason: str = ""

    @property
    def wanted(self) -> bool:
        return self.tier in ("core", "adjacent")

    @property
    def action(self) -> str:
        """push = notify now; check = read the description first; drop = not for us."""
        if not self.wanted or self.loc == "no":
            return "drop"
        return "push" if self.loc == "yes" else "check"

    def as_rule(self) -> dict:
        return {"tier": self.tier, "loc": self.loc, "area": self.area, "kind": self.kind,
                "reason": self.reason}


def _norm(s: str | None) -> str:
    s = (s or "").lower().replace("–", "-").replace("—", "-").replace(".", "")
    return re.sub(r"\s+", " ", s).strip()


# ---- title ---------------------------------------------------------------

def title_tier(title: str, cfg: Config) -> tuple[str, str]:
    raw = (title or "").lower()
    t = _norm(title)
    tc = cfg["search"]["titles"]
    for pat in tc.get("exclude", []):
        if re.search(pat, raw) or re.search(pat, t):
            return "excluded", f"title excluded by /{pat}/"
    for tier in ("core", "adjacent"):
        for phrase in tc.get(tier, []):
            p = _norm(phrase)
            if re.search(r"(?<![a-z])" + re.escape(p) + r"s?(?![a-z])", t) or \
               re.search(r"(?<![a-z])" + re.escape(p.replace("-", " ")) + r"s?(?![a-z])", t.replace("-", " ")):
                return tier, f"title matches '{phrase}'"
    return "none", "title not a target role"


# ---- location ------------------------------------------------------------

def _states(raw: str, text: str) -> set[str]:
    found = {US_STATES[m.group(1)] for m in _STATE_NAME.finditer(text)}
    if not _CA_PROVINCE.search(raw):
        for m in _STATE_ABBR.finditer(raw):
            if m.group(1) in _ABBR:
                found.add(m.group(1))
    # "Washington" alone is often DC; "New York" the city. Both stay as states: neither is home.
    return found


def _area(text: str, raw: str, areas: list[dict]) -> str | None:
    if _CA_PROVINCE.search(raw) or re.search(r"\b(british columbia|canada)\b", text):
        return None
    for area in areas:
        for token in area.get("match", []):
            tok = _norm(token)
            if not re.search(r"(?<![a-z])" + re.escape(tok) + r"(?![a-z])", text):
                continue
            if tok == "portland" and re.search(r"\bmaine\b|,\s*me\b", text):
                continue
            return area["name"]
    return None


def _home_states(areas: list[dict]) -> set[str]:
    out = set()
    for area in areas:
        for token in area.get("match", []):
            t = _norm(token)
            if t in US_STATES:
                out.add(US_STATES[t])
            m = re.search(r",\s*([a-z]{2})$", t)
            if m and m.group(1).upper() in _ABBR:
                out.add(m.group(1).upper())
    return out


def _specific_place(text: str) -> str:
    """What is left of a location once remote words, country words and states are removed."""
    t = _FILLER.sub(" ", text)
    t = _STATE_NAME.sub(" ", t)
    t = re.sub(r"\b[a-z]{2}\b", " ", t)
    return re.sub(r"[^a-z]+", " ", t).strip()


def _segment(raw: str, cfg: Config, remote_flag: bool, us_known: bool | None) -> tuple[str, str | None, str, str]:
    """→ (verdict, area, kind, reason) for one location segment."""
    areas = cfg["search"]["areas"]
    text = _norm(raw)
    if not text:
        if remote_flag and us_known:
            return "yes", None, "", "remote, US"
        return "maybe", None, "unknown", "no location given"
    if re.fullmatch(r"\d+ locations?|multiple locations|various( locations)?", text):
        return "maybe", None, "unknown", "several locations, not listed"

    area = _area(text, raw, areas)
    if area:
        return "yes", area, "", f"in {area}"

    states = _states(raw, text)
    fm = _FOREIGN.search(text)
    foreign = bool(fm or _CA_PROVINCE.search(raw))
    us_explicit = bool(_US.search(text) or _NORTH_AMERICA.search(text) or _STATE_NAME.search(text))
    if fm and states and not us_explicit:
        # "Munich, DE" is Germany, not Delaware, unless it is a known American twin.
        if not any((fm.group(1), st) in _US_TWINS for st in states):
            states = set()
    has_us = us_explicit or bool(states) or us_known is True
    if us_known is False and not (_US.search(text) or _NORTH_AMERICA.search(text)):
        return "no", None, "", "outside the US"
    if foreign and not has_us:
        return "no", None, "", "outside the US"

    remote = bool(_REMOTE.search(text)) or remote_flag
    if remote:
        if not cfg["search"].get("remote_us", True):
            return "elsewhere", None, "", "remote roles are switched off"
        if states:
            if states & _home_states(areas):
                return "yes", None, "", "remote, home state eligible"
            return "maybe", None, "state_limited", f"remote, limited to {', '.join(sorted(states))}"
        place = _specific_place(text)
        if place:
            return "maybe", None, "remote_tied_to_place", f"remote, tied to {place}"
        if has_us:
            return "yes", None, "", "remote, US"
        return "maybe", None, "remote_unknown_country", "remote, country not stated"

    if _ONLY_US.match(text):
        return "maybe", None, "us_unspecified", "United States, remote not stated"
    if re.fullmatch(r"vancouver", text):
        return "maybe", None, "ambiguous_city", "Vancouver, state or province not stated"
    return "elsewhere", None, "", f"based in {raw.strip()}"


_RANK = {"yes": 3, "maybe": 2, "elsewhere": 1, "no": 0}


def locate(location: str | None, cfg: Config, remote: bool | None = None,
           workplace: str | None = None, country: str | None = None) -> tuple[str, str | None, str, str]:
    us_known = None
    if country:
        us_known = _norm(country) in _US_COUNTRY or country.strip().lower() in _US_COUNTRY
    remote_flag = bool(remote) or (workplace or "").lower() == "remote"
    raw = location or ""
    if re.search(r"anywhere in the (continental |contiguous )?(us|usa|united states)\b", _norm(raw)):
        return "yes", None, "", "remote, US"
    segments = [s for s in re.split(r"\s*(?:;|\||\n|•| or | and |/(?= )|(?<= )/)\s*", raw) if s.strip()] or [""]
    best = ("no", None, "", "outside the US")
    for seg in segments:
        got = _segment(seg, cfg, remote_flag, us_known)
        if _RANK[got[0]] > _RANK[best[0]]:
            best = got
    return best


def match(title: str, location: str | None, cfg: Config, remote: bool | None = None,
          workplace: str | None = None, country: str | None = None) -> Match:
    tier, treason = title_tier(title, cfg)
    loc, area, kind, lreason = locate(location, cfg, remote, workplace, country)
    if tier in ("core", "adjacent") and not area:
        hint = _TITLE_FOREIGN.search(_norm(title))
        if hint:
            if loc == "yes":
                loc, kind, lreason = "maybe", "title_region", f"title mentions {hint.group(0)}"
            else:
                loc, lreason = "no", f"title mentions {hint.group(0)}"
    return Match(tier=tier, loc=loc, area=area, kind=kind, reason=f"{treason}; {lreason}")


def match_posting(p, cfg: Config) -> Match:
    return match(p.title, p.location, cfg, p.remote, p.workplace, p.country)


# ---- second look, once the description is in hand ------------------------

_US_REMOTE_TEXT = re.compile(
    r"remote\W{0,25}(us|usa|united states|u s)\b|\b(us|usa|united states)\W{0,15}remote"
    r"|anywhere in the (us|united states|u s)|(within|across|throughout) the (us|united states|u s)"
    r"|us[- ]based|remote[- ]first|based in the (us|united states)")
_REMOTE_TEXT = re.compile(
    r"(fully|100%|completely|entirely|primarily) remote|remote[- ](first|friendly|eligible|position|role|"
    r"opportunity|based|work|team)|(position|role|job|opportunity) is (fully |100% )?remote"
    r"|work(ing)? (fully )?remotely|work from (home|anywhere)|open to remote|location:? remote"
    r"|this is a remote|remote (within|in|across|from)")
_ONSITE_TEXT = re.compile(
    r"not (a |an )?remote|(on-?site|in[- ]office|in the office|in person)[^.]{0,60}(\d|days|required|per week|weekly)"
    r"|hybrid[^.]{0,60}(\d|days|required|per week)|must (live|reside|be located|be based) (in|within|near)"
    r"|commut\w+ distance|relocation (is )?required")
_US_SIGNALS = re.compile(r"401\s?\(?k\)?|\$\s?\d{2,3},\d{3}|equal opportunity employer|authorized to work in the (us|united states|u s)")


def refine(m: Match, description: str | None, cfg: Config) -> Match:
    """Use the description to settle a 'maybe' or rescue an 'elsewhere'."""
    if m.loc not in ("maybe", "elsewhere") or not description:
        return m
    d = _norm(description)
    remote_said = bool(_REMOTE_TEXT.search(d) or _US_REMOTE_TEXT.search(d))
    onsite_said = bool(_ONSITE_TEXT.search(d))
    us_said = bool(_US_REMOTE_TEXT.search(d) or _US_SIGNALS.search(d))
    foreign_said = len(_FOREIGN.findall(d)) > 6 and not us_said

    out = Match(**{**m.__dict__})
    if m.loc == "elsewhere":
        if remote_said and not onsite_said:
            out.loc, out.kind = "maybe", "remote_in_description"
            out.reason += "; description says remote"
        else:
            out.loc = "no"
            out.reason += "; description does not offer remote"
        return out

    if m.kind == "remote_unknown_country":
        if us_said and not foreign_said:
            out.loc, out.kind = "yes", ""
            out.reason += "; description confirms US"
        elif foreign_said:
            out.loc = "no"
            out.reason += "; description points outside the US"
    elif m.kind in ("us_unspecified", "unknown"):
        if remote_said and us_said and not onsite_said:
            out.loc, out.kind = "yes", ""
            out.reason += "; description says remote"
    elif m.kind == "state_limited":
        home = {n for n, a in US_STATES.items() if a in _home_states(cfg["search"]["areas"])}
        if any(re.search(r"\b" + n + r"\b", d) for n in home) and remote_said:
            out.loc, out.kind = "yes", ""
            out.reason += "; description lists a home state"
    return out


# ---- pay -----------------------------------------------------------------

_PAY_RANGE = re.compile(
    r"\$\s?(\d{2,3}(?:,\d{3})(?:\.\d\d)?|\d{2,3}(?:\.\d)?\s?[kK])\s*(?:-|–|—|to|and)\s*\$?\s?"
    r"(\d{2,3}(?:,\d{3})(?:\.\d\d)?|\d{2,3}(?:\.\d)?\s?[kK])")


def _money(s: str) -> int:
    s = s.replace(",", "").strip()
    if s[-1] in "kK":
        return int(float(s[:-1]) * 1000)
    return int(float(s))


def parse_pay(text: str | None) -> tuple[int | None, int | None]:
    """Find posted annual pay ranges in free text → (lowest low, highest high)."""
    lows, highs = [], []
    for m in _PAY_RANGE.finditer(text or ""):
        try:
            lo, hi = _money(m.group(1)), _money(m.group(2))
        except ValueError:
            continue
        if 30000 <= lo <= hi <= 700000:
            lows.append(lo)
            highs.append(hi)
    if not lows:
        return None, None
    return min(lows), max(highs)


def pay_check(comp_min: int | None, comp_max: int | None, cfg: Config) -> str:
    """below_floor | below_target | ok | unknown, judged on the top of the posted range."""
    if not comp_max:
        return "unknown"
    s = cfg["search"]["salary"]
    if s.get("floor") and comp_max < s["floor"]:
        return "below_floor"
    if s.get("target") and comp_max < s["target"]:
        return "below_target"
    return "ok"
