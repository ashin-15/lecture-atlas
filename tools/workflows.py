"""Static policy for GitHub Actions workflows (no network; proposed code never gets write access)."""

import re
from pathlib import Path

import yaml

PINNED = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
INJECTION = re.compile(r"\$\{\{[^}]*\bgithub\.(event|head_ref)\b")
SAFE_TRIGGERS = {"pull_request", "push", "workflow_dispatch"}
MAX_TIMEOUT = 30
MAX_RETENTION = 7
RELEASE_FILE = "release.yml"
# job -> (environment that gates it, job it must depend on)
WRITER_IF = (
    "inputs.approved_sha256 != '' && github.event_name == 'workflow_dispatch' "
    "&& github.ref == 'refs/heads/main' && vars.RELEASE_ENVIRONMENTS_PROTECTED == 'true'"
)
WRITERS = {"stage": ("release", "verify"), "publish": ("release-publish", "stage")}


def check_workflow(name: str, doc: dict) -> list[str]:
    errors = []

    def err(message):
        errors.append(f"{name}: {message}")

    triggers = doc.get("on", doc.get(True))
    triggers = set(triggers) if isinstance(triggers, (dict, list)) else {triggers}
    release = name == RELEASE_FILE
    if release and triggers != {"workflow_dispatch"}:
        err("a release workflow must run only on manual workflow_dispatch")
    if not release and not triggers <= SAFE_TRIGGERS:
        err(f"triggers {sorted(triggers - SAFE_TRIGGERS)} may run proposed code with a write token")
    if not release and "secrets." in str(doc):
        err("a check workflow may not read secrets")
    if doc.get("permissions") != {"contents": "read"}:
        err("top-level permissions must be exactly contents: read")
    jobs = doc.get("jobs") or {}
    if not jobs:
        err("no jobs")
    for job_id, job in jobs.items():
        where = f"job {job_id}"
        timeout = job.get("timeout-minutes")
        if not isinstance(timeout, int) or not 0 < timeout <= MAX_TIMEOUT:
            err(f"{where} needs timeout-minutes of at most {MAX_TIMEOUT}")
        if job.get("runs-on") != "ubuntu-24.04":
            err(f"{where} must run on the pinned runner ubuntu-24.04")
        perms = job.get("permissions")
        gate = WRITERS.get(job_id) if release else None
        if perms is not None and perms != {"contents": "read"}:
            if not (gate and perms == {"contents": "write"}):
                err(f"{where} may not hold {perms}; only the release stage and publish jobs may write")
        if gate:
            environment, needs = gate
            if job.get("environment") != environment:
                err(f"{where} writes releases and needs the {environment} approval environment")
            if needs not in ([job.get("needs")] if isinstance(job.get("needs"), str) else job.get("needs") or []):
                err(f"{where} must depend on {needs}")
            if " ".join(str(job.get("if", "")).split()) != WRITER_IF:
                err(f"{where} must run exactly when: {WRITER_IF}")
        elif "environment" in job:
            err(f"{where} may not use an environment")
        for step in job.get("steps") or []:
            uses = step.get("uses")
            if uses and not uses.startswith("./") and not PINNED.fullmatch(uses):
                err(f"{where} step uses {uses!r}, which is not pinned to a full commit")
            if uses and uses.startswith("actions/checkout@"):
                if (step.get("with") or {}).get("persist-credentials") is not False:
                    err(f"{where} checkout must set persist-credentials: false")
            if uses and uses.startswith("actions/upload-artifact@"):
                days = (step.get("with") or {}).get("retention-days")
                if not isinstance(days, int) or not 0 < days <= MAX_RETENTION:
                    err(f"{where} upload needs retention-days of at most {MAX_RETENTION}")
            if INJECTION.search(step.get("run") or ""):
                err(f"{where} interpolates event data in a script; pass it through env")
    return errors


def check_all(root: Path) -> list[str]:
    folder = root / ".github/workflows"
    files = sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")])
    if not files:
        return ["no workflows found"]
    errors = []
    for path in files:
        errors += check_workflow(path.name, yaml.safe_load(path.read_text()))
    return errors
