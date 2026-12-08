"""Small helpers shared by the dashboard tests."""
import re

from headstart import approval, db


def page_approval_form(client, job_id: int) -> dict | None:
    """The approve form's hidden fields as the job page renders them, or None when the page shows no form."""
    html = client.get(f"/job/{job_id}").text
    pid = re.search(r'name="packet_id" value="(\d+)"', html)
    rev = re.search(r'name="revision" value="([0-9a-f]*)"', html)
    if not pid or not rev:
        return None
    return {"packet_id": pid.group(1), "revision": rev.group(1)}


def approve_form(cfg, job_id: int) -> dict:
    """What the page would send to approve the latest version as it reads now."""
    p = db.latest_packet(job_id)
    return {"packet_id": str(p["id"]), "revision": approval.snapshot(db.job(job_id), p, cfg)["revision"]}


def approve(client, cfg, job_id: int):
    return client.post(f"/job/{job_id}/approve", data=approve_form(cfg, job_id))


def latest_id(job_id: int) -> str:
    return str(db.latest_packet(job_id)["id"])
