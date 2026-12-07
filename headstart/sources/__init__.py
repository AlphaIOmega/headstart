"""Job-board adapters.

Every adapter module exposes:

    async fetch_list(client, board, company, cfg) -> list[Posting]
    async fetch_detail(client, board, native_id, cfg) -> dict   # description, questions, comp…

`board` is the ATS-specific token. For Workday it is "host|tenant|site"; for "page" it is the
address of the careers page itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


class BoardDown(Exception):
    """The board's host answered with an outage or maintenance page instead of job data (Workday
    redirects every tenant in a data centre to static.community.workday.com/maintenance-page.html).
    The scanner treats it like a 5xx: the platform is down, the board has not moved."""


@dataclass
class Posting:
    source: str
    board: str
    native_id: str           # the board's own id for the posting
    company: str
    title: str

    location: Optional[str] = None      # human-readable; several places joined with "; "
    remote: Optional[bool] = None       # the board's own remote flag, when it has one
    workplace: Optional[str] = None     # remote | hybrid | onsite, when stated
    country: Optional[str] = None       # when the board states it
    url: Optional[str] = None
    apply_url: Optional[str] = None
    description: Optional[str] = None   # plain text
    department: Optional[str] = None
    comp: Optional[str] = None
    comp_min: Optional[int] = None      # annual, USD, when parseable
    comp_max: Optional[int] = None
    questions: Optional[list] = None
    posted_at: Optional[str] = None     # ISO 8601 UTC; only a true first-published date
    posted_precise: bool = True         # False when the board only gives a coarse age

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.board}:{self.native_id}"


def get(source: str):
    from . import ashby, bamboohr, greenhouse, jibe, lever, page, rippling, smartrecruiters, ukg, workable, workday
    return {
        "greenhouse": greenhouse, "lever": lever, "ashby": ashby,
        "smartrecruiters": smartrecruiters, "workday": workday,
        "rippling": rippling, "bamboohr": bamboohr, "workable": workable,
        "jibe": jibe, "ukg": ukg, "page": page,
    }.get(source)


# "page" is not a job board: it is a company's own careers page, read link by link (sources/page.py).
SOURCE_NAMES = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday",
                "rippling", "bamboohr", "workable", "jibe", "ukg", "page")
SOURCE_TEXT = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "smartrecruiters": "SmartRecruiters",
               "workday": "Workday", "rippling": "Rippling", "bamboohr": "BambooHR", "workable": "Workable",
               "jibe": "iCIMS career site", "ukg": "UKG", "page": "careers page"}
