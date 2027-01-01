"""Merge requests and issues on GitLab, in the shapes `gh --json` returns."""

import asyncio
from urllib.parse import quote

import httpx
from fastapi import HTTPException

DRAFT_PREFIXES = ("DRAFT:", "[DRAFT]", "(DRAFT)")
STATES = {"opened": "OPEN", "locked": "OPEN", "closed": "CLOSED", "merged": "MERGED"}
# GitLab is still working out whether these can merge.
UNCHECKED = ("unchecked", "checking", "preparing", "approvals_syncing")
JOB_STATES = {"success": "SUCCESS", "failed": "FAILURE", "canceled": "CANCELLED", "skipped": "SKIPPED", "manual": "NEUTRAL"}
JOB_BUCKETS = {"success": "pass", "failed": "fail", "canceled": "skip", "skipped": "skip", "manual": "skip"}


async def detect(base):
    """'gitlab' when the host serves GitLab's API, otherwise None."""
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            response = await client.get(f"{base}/api/v4/version")
        except httpx.HTTPError:
            return None
    # GitLab marks every API response with this header, signed in or not.
    return "gitlab" if "x-gitlab-meta" in response.headers else None


def user(account):
    return {"login": account["username"]} if account else None


def message(body):
    """GitLab's error message, which can be a string, a list, or field errors."""
    error = body.get("message") or body.get("error") if isinstance(body, dict) else None
    if isinstance(error, list):
        return "; ".join(map(str, error))
    if isinstance(error, dict):
        return "; ".join(f"{field} {' '.join(map(str, value)) if isinstance(value, list) else value}" for field, value in error.items())
    return error


class GitLab:
    def __init__(self, forge, token):
        self.host = forge["host"]
        self.project = f"/projects/{quote(forge['owner'] + '/' + forge['repo'], safe='')}"
        self.client = httpx.AsyncClient(
            base_url=f"{forge['base']}/api/v4", headers={"Authorization": f"Bearer {token}"}, timeout=30,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()

    async def send(self, method, path, **options):
        try:
            response = await self.client.request(method, path, **options)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Cannot reach {self.host}") from exc
        if response.status_code >= 400:
            try:
                error = message(response.json())
            except ValueError:
                error = None
            if response.status_code == 401:
                error = f"{self.host} rejected the saved token. Connect again."
            raise HTTPException(400, error or f"{self.host} returned {response.status_code}")
        return response

    async def request(self, method, path, **options):
        response = await self.send(method, path, **options)
        if "json" in response.headers.get("content-type", ""):
            return response.json()
        return response.text

    async def account(self):
        return (await self.request("GET", "/user"))["username"]

    async def capabilities(self):
        project, merges = await asyncio.gather(
            self.request("GET", self.project),
            self.send("GET", f"{self.project}/merge_requests", params={"state": "opened", "per_page": 1}),
        )
        # GitLab leaves out the total when it is too costly to count.
        total = merges.headers.get("x-total")
        return {
            "available": True,
            "default_branch": project.get("default_branch") or "main",
            "issues": project.get("issues_enabled") is not False,
            "open_pull_requests": int(total) if total else None,
            "open_issues": project.get("open_issues_count"),
        }

    async def jobs(self, pipeline):
        if not pipeline:
            return []
        # A merge request from a fork can run its pipeline in the fork.
        return await self.request("GET", f"/projects/{pipeline['project_id']}/pipelines/{pipeline['id']}/jobs", params={"per_page": 100})

    async def head(self, number):
        """The merge request's branch, and the ref GitLab keeps for its head."""
        merge = await self.request("GET", f"{self.project}/merge_requests/{number}")
        return merge["source_branch"], f"merge-requests/{number}/head"

    @staticmethod
    def merge(merge):
        status = merge.get("detailed_merge_status")
        return {
            "number": merge["iid"],
            "title": merge["title"],
            "state": STATES.get(merge["state"], merge["state"].upper()),
            "isDraft": merge.get("draft", False),
            "author": user(merge.get("author")),
            "headRefName": merge["source_branch"],
            "headRefOid": merge.get("sha") or "",
            "baseRefName": merge["target_branch"],
            "url": merge["web_url"],
            "body": merge.get("description") or "",
            "mergeable": "CONFLICTING" if merge.get("has_conflicts") or status == "conflict" else "UNKNOWN" if status in UNCHECKED else "MERGEABLE",
            "labels": [{"name": label} for label in merge.get("labels") or []],
            "assignees": [user(account) for account in merge.get("assignees") or []],
            "reviewRequests": [user(account) for account in merge.get("reviewers") or []],
            "updatedAt": merge.get("updated_at"),
        }

    @staticmethod
    def issue(issue):
        return {
            "number": issue["iid"],
            "title": issue["title"],
            "state": STATES.get(issue["state"], issue["state"].upper()),
            "author": user(issue.get("author")),
            "labels": [{"name": label} for label in issue.get("labels") or []],
            "assignees": [user(account) for account in issue.get("assignees") or []],
            "url": issue["web_url"],
            "updatedAt": issue.get("updated_at"),
        }

    @staticmethod
    def note(note):
        return {"id": str(note["id"]), "body": note.get("body") or "", "createdAt": note.get("created_at"), "author": user(note.get("author"))}

    @staticmethod
    def job_state(job):
        return "NEUTRAL" if job.get("status") == "failed" and job.get("allow_failure") else JOB_STATES.get(job.get("status"), "PENDING")

    async def pull_requests(self, view, number=0, state="open", search=""):
        merges = f"{self.project}/merge_requests"
        if view == "list":
            params = {"state": {"open": "opened"}.get(state, state), "order_by": "updated_at", "per_page": 50}
            if search.strip():
                params["search"] = search.strip()
            items = await self.request("GET", merges, params=params)
            return {"items": [self.merge(merge) for merge in items], "search": search.strip()}
        merge = await self.request("GET", f"{merges}/{number}")
        if view == "diff":
            return {"diff": await self.request("GET", f"{merges}/{number}/raw_diffs"), "headRefOid": merge.get("sha") or ""}
        jobs = await self.jobs(merge.get("head_pipeline"))
        if view == "checks":
            return {"items": [
                {"name": job.get("name") or "", "state": job.get("status") or "", "description": job.get("stage") or "",
                 "link": job.get("web_url") or "",
                 "bucket": "skip" if job.get("status") == "failed" and job.get("allow_failure") else JOB_BUCKETS.get(job.get("status"), "pending")}
                for job in jobs
            ]}
        approvals, reviewers, discussions = await asyncio.gather(
            self.request("GET", f"{merges}/{number}/approvals"),
            self.request("GET", f"{merges}/{number}/reviewers"),
            self.request("GET", f"{merges}/{number}/discussions", params={"per_page": 100}),
        )
        changes = [reviewer for reviewer in reviewers if reviewer.get("state") == "requested_changes"]
        decision = (
            "CHANGES_REQUESTED" if changes
            else "APPROVED" if approvals.get("approved") and approvals.get("approved_by")
            else "REVIEW_REQUIRED" if reviewers or approvals.get("approvals_left") else ""
        )
        notes = [note for discussion in discussions for note in discussion.get("notes") or [] if not note.get("system")]
        return {
            **self.merge(merge),
            "reviewDecision": decision,
            "comments": [self.note(note) for note in notes if note.get("type") != "DiffNote"],
            "reviews": [
                *({"id": f"approval-{entry['user']['id']}", "body": "", "state": "APPROVED", "author": user(entry["user"])} for entry in approvals.get("approved_by") or []),
                *({"id": f"changes-{entry['user']['id']}", "body": "", "state": "CHANGES_REQUESTED", "author": user(entry["user"])} for entry in changes),
            ],
            "statusCheckRollup": [
                {"context": job.get("name") or "", "state": self.job_state(job), "targetUrl": job.get("web_url") or ""}
                for job in jobs
            ],
            # A comment on removed lines has no line in the new file.
            "reviewComments": [
                {**self.note(note), "path": position.get("new_path") or position.get("old_path") or "",
                 "line": position.get("new_line"), "startLine": None}
                for note in notes if note.get("type") == "DiffNote" and not note.get("resolved")
                for position in [note.get("position") or {}]
            ],
        }

    async def pull_request_action(self, action, number=0, title="", body="", base="", head="", draft=False, method="squash", head_oid: str = ""):
        merges = f"{self.project}/merge_requests"
        if action == "request-changes":
            raise HTTPException(400, "GitLab's API can't request changes. Leave a comment instead.")
        if action == "merge" and method == "rebase":
            raise HTTPException(400, "GitLab merges with the project's merge method. Choose squash or merge.")
        if action == "create":
            # GitLab marks a draft by its title prefix.
            await self.request("POST", merges, json={"title": f"Draft: {title}" if draft else title, "description": body, "source_branch": head, "target_branch": base})
        elif action in ("close", "reopen"):
            await self.request("PUT", f"{merges}/{number}", json={"state_event": action})
        elif action == "edit":
            await self.request("PUT", f"{merges}/{number}", json={"title": title, "description": body})
        elif action == "ready":
            title = (await self.request("GET", f"{merges}/{number}"))["title"]
            prefix = next((prefix for prefix in DRAFT_PREFIXES if title.upper().startswith(prefix)), "")
            await self.request("PUT", f"{merges}/{number}", json={"title": title[len(prefix):].lstrip()})
        elif action in ("comment", "review-comment"):
            await self.request("POST", f"{merges}/{number}/notes", json={"body": body})
        elif action in ("approve", "merge"):
            try:
                if action == "approve":
                    await self.request("POST", f"{merges}/{number}/approve", json={"sha": head_oid} if head_oid else None)
                else:
                    await self.request("PUT", f"{merges}/{number}/merge", json={"squash": method == "squash", **({"sha": head_oid} if head_oid else {})})
            except HTTPException as exc:
                if head_oid and "sha does not match" in exc.detail.lower():
                    raise HTTPException(409, "This pull request changed. Open the Code tab to review the latest commits first.") from exc
                raise
            if action == "approve" and body.strip():
                await self.request("POST", f"{merges}/{number}/notes", json={"body": body})
        elif action == "update-branch":
            # GitLab updates a merge request's branch by rebasing it.
            await self.request("PUT", f"{merges}/{number}/rebase")
        return {"message": ""}

    async def issues(self, view, number=0, state="open", search=""):
        issues = f"{self.project}/issues"
        if view == "list":
            params = {"state": {"open": "opened"}.get(state, state), "order_by": "updated_at", "per_page": 50}
            if search.strip():
                params["search"] = search.strip()
            items = await self.request("GET", issues, params=params)
            return {"items": [self.issue(issue) for issue in items], "search": search.strip()}
        issue, notes = await asyncio.gather(
            self.request("GET", f"{issues}/{number}"),
            self.request("GET", f"{issues}/{number}/notes", params={"sort": "asc", "order_by": "created_at", "per_page": 100}),
        )
        return {
            **self.issue(issue),
            "body": issue.get("description") or "",
            "createdAt": issue.get("created_at"),
            "comments": [self.note(note) for note in notes if not note.get("system")],
        }

    async def issue_action(self, action, number=0, title="", body="", reason="completed"):
        issues = f"{self.project}/issues"
        if action == "create":
            await self.request("POST", issues, json={"title": title, "description": body})
        elif action == "edit":
            await self.request("PUT", f"{issues}/{number}", json={"title": title, "description": body})
        elif action == "comment" or (action in ("close", "reopen") and body.strip()):
            await self.request("POST", f"{issues}/{number}/notes", json={"body": body})
        # GitLab has no close reason, so `reason` is not sent.
        if action in ("close", "reopen"):
            await self.request("PUT", f"{issues}/{number}", json={"state_event": action})
        return {"message": ""}
