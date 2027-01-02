"""Pull requests and issues on Gitea and Forgejo, in the shapes `gh --json` returns."""

import asyncio
from typing import Any
from urllib.parse import urljoin

import httpx
from fastapi import HTTPException

WIP_PREFIXES = ("WIP:", "[WIP]")
REVIEW_EVENTS = {"approve": "APPROVED", "request-changes": "REQUEST_CHANGES", "review-comment": "COMMENT"}
REVIEW_STATES = {"REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}
CHECK_STATES = {"success": "SUCCESS", "failure": "FAILURE", "error": "ERROR", "warning": "NEUTRAL", "skipped": "SKIPPED"}
CHECK_BUCKETS = {"success": "pass", "failure": "fail", "error": "fail", "warning": "skip", "skipped": "skip"}


async def detect(base):
    """'gitea' or 'forgejo' when the host serves their API, otherwise None."""
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            response = await client.get(f"{base}/api/v1/version")
            if response.status_code != 200 or not isinstance(response.json(), dict) or "version" not in response.json():
                return None
            # Only Forgejo serves its own version endpoint.
            response = await client.get(f"{base}/api/forgejo/v1/version")
            return "forgejo" if response.status_code == 200 else "gitea"
        except (httpx.HTTPError, ValueError):
            return None


def user(account):
    return {"login": account["login"]} if account else None


class Gitea:
    def __init__(self, forge, token):
        self.host = forge["host"]
        self.base = forge["base"]
        self.repo = f"/repos/{forge['owner']}/{forge['repo']}"
        self.client = httpx.AsyncClient(
            base_url=f"{forge['base']}/api/v1", headers={"Authorization": f"token {token}"}, timeout=30,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()

    async def send(self, method: str, path: str, **options: Any) -> httpx.Response:
        try:
            response = await self.client.request(method, path, **options)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Cannot reach {self.host}") from exc
        if response.status_code >= 400:
            try:
                message = response.json().get("message")
            except (ValueError, AttributeError):
                message = None
            if response.status_code == 401:
                message = f"{self.host} rejected the saved token. Connect again."
            raise HTTPException(400, message or f"{self.host} returned {response.status_code}")
        return response

    async def request(self, method, path, **options):
        response = await self.send(method, path, **options)
        if "json" in response.headers.get("content-type", ""):
            return response.json()
        return response.text

    async def account(self):
        return (await self.request("GET", "/user"))["login"]

    async def capabilities(self):
        repo = await self.request("GET", self.repo)
        return {
            "available": True,
            "default_branch": repo.get("default_branch") or "main",
            "issues": repo.get("has_issues", True),
            "open_pull_requests": repo.get("open_pr_counter"),
            "open_issues": repo.get("open_issues_count"),
        }

    async def statuses(self, sha):
        statuses = (await self.request("GET", f"{self.repo}/commits/{sha}/status")).get("statuses") or []
        # Gitea Actions links its runs with a path on the host.
        return [{**status, "target_url": urljoin(f"{self.base}/", status["target_url"]) if status.get("target_url") else ""} for status in statuses]

    async def head(self, number):
        """The pull request's branch, and the ref Gitea keeps for its head."""
        pr = await self.request("GET", f"{self.repo}/pulls/{number}")
        return pr["head"]["ref"], f"pull/{number}/head"

    @staticmethod
    def pull(pr):
        return {
            "number": pr["number"],
            "title": pr["title"],
            "state": "MERGED" if pr.get("merged") else pr["state"].upper(),
            "isDraft": pr.get("draft", False),
            "author": user(pr.get("user")),
            "headRefName": pr["head"]["ref"],
            "baseRefName": pr["base"]["ref"],
            "url": pr["html_url"],
            "body": pr.get("body") or "",
            "mergeable": "MERGEABLE" if pr.get("mergeable") else "CONFLICTING",
            "labels": [{"name": label["name"]} for label in pr.get("labels") or []],
            "assignees": [user(account) for account in pr.get("assignees") or []],
            "updatedAt": pr.get("updated_at"),
        }

    @staticmethod
    def issue(issue):
        return {
            "number": issue["number"],
            "title": issue["title"],
            "state": issue["state"].upper(),
            "author": user(issue.get("user")),
            "labels": [{"name": label["name"]} for label in issue.get("labels") or []],
            "assignees": [user(account) for account in issue.get("assignees") or []],
            "url": issue["html_url"],
            "updatedAt": issue.get("updated_at"),
        }

    @staticmethod
    def comment(comment):
        return {"id": str(comment["id"]), "body": comment.get("body") or "", "createdAt": comment.get("created_at"), "author": user(comment.get("user"))}

    async def pull_requests(self, view, number=0, state="open", search=""):
        if view == "list":
            # Gitea has no merged state: merged and closed pull requests are both closed.
            states = {"open": "open", "all": "all"}.get(state, "closed")
            if search.strip():
                # Search results are issues; their `pull_request` part carries what the list shows.
                found = await self.request("GET", f"{self.repo}/issues", params={"type": "pulls", "state": states, "q": search.strip(), "limit": 50})
                items = [
                    {**self.issue(issue), "state": "MERGED" if meta.get("merged") else issue["state"].upper(), "isDraft": meta.get("draft", False),
                     "headRefName": "", "baseRefName": "", "body": "", "mergeable": "UNKNOWN"}
                    for issue in found for meta in [issue.get("pull_request") or {}]
                ]
            else:
                pulls = await self.request("GET", f"{self.repo}/pulls", params={"state": states, "sort": "recentupdate", "limit": 50})
                items = [self.pull(pr) for pr in pulls]
            if state in ("closed", "merged"):
                items = [item for item in items if (item["state"] == "MERGED") == (state == "merged")]
            return {"items": items, "search": search.strip()}
        if view == "diff":
            return {"diff": await self.request("GET", f"{self.repo}/pulls/{number}.diff")}
        pr = await self.request("GET", f"{self.repo}/pulls/{number}")
        statuses = await self.statuses(pr["head"]["sha"])
        if view == "checks":
            return {"items": [
                {"name": status.get("context") or "", "state": status.get("status") or "", "description": status.get("description") or "",
                 "link": status.get("target_url") or "", "bucket": CHECK_BUCKETS.get(status.get("status"), "pending")}
                for status in statuses
            ]}
        reviews_response, comments = await asyncio.gather(
            self.send("GET", f"{self.repo}/pulls/{number}/reviews", params={"limit": 50, "page": 1}),
            self.request("GET", f"{self.repo}/issues/{number}/comments"),
        )
        reviews = reviews_response.json()
        total = int(reviews_response.headers.get("x-total-count") or 0)
        page = 2
        while reviews and len(reviews) < total:
            page_reviews = await self.request(
                "GET", f"{self.repo}/pulls/{number}/reviews", params={"limit": 50, "page": page}
            )
            if not page_reviews:
                break
            reviews.extend(page_reviews)
            page += 1
        threads = await asyncio.gather(*(
            self.request("GET", f"{self.repo}/pulls/{number}/reviews/{review['id']}/comments")
            for review in reviews if review.get("comments_count")
        ))
        official_states = {
            review.get("state") for review in reviews if review.get("official") and not review.get("dismissed")
        }
        review_requests = [
            user(review.get("user")) or {"name": review["team"]["name"]}
            for review in reviews
            if review.get("state") == "REQUEST_REVIEW" and (review.get("user") or review.get("team"))
        ]
        decision = (
            "CHANGES_REQUESTED" if "REQUEST_CHANGES" in official_states
            else "REVIEW_REQUIRED" if "REQUEST_REVIEW" in official_states
            else "APPROVED" if "APPROVED" in official_states
            else "REVIEW_REQUIRED" if review_requests else ""
        )
        return {
            **self.pull(pr),
            "reviewRequests": review_requests,
            "reviewDecision": decision,
            "comments": [self.comment(comment) for comment in comments],
            "reviews": [
                {"id": str(review["id"]), "body": review.get("body") or "", "state": REVIEW_STATES.get(review["state"], review["state"]), "author": user(review.get("user"))}
                for review in reviews if review.get("state") not in ("PENDING", "REQUEST_REVIEW")
            ],
            "statusCheckRollup": [
                {"context": status.get("context") or "", "state": CHECK_STATES.get(status.get("status"), "PENDING"), "targetUrl": status.get("target_url") or ""}
                for status in statuses
            ],
            # `position` is the line in the new file; 0 means the comment is on removed or outdated code.
            "reviewComments": [
                {"id": str(comment["id"]), "body": comment.get("body") or "", "author": user(comment.get("user")),
                 "path": comment.get("path") or "", "line": comment.get("position") or None, "startLine": None}
                for thread in threads for comment in thread if not comment.get("resolver")
            ],
        }

    async def pull_request_action(self, action, number=0, title="", body="", base="", head="", draft=False, method="squash"):
        pulls = f"{self.repo}/pulls"
        if action == "create":
            # Gitea marks a draft by its title prefix.
            await self.request("POST", pulls, json={"title": f"WIP: {title}" if draft else title, "body": body, "base": base, "head": head})
        elif action in ("close", "reopen"):
            await self.request("PATCH", f"{pulls}/{number}", json={"state": "closed" if action == "close" else "open"})
        elif action == "edit":
            await self.request("PATCH", f"{pulls}/{number}", json={"title": title, "body": body})
        elif action == "ready":
            title = (await self.request("GET", f"{pulls}/{number}"))["title"]
            prefix = next((prefix for prefix in WIP_PREFIXES if title.upper().startswith(prefix)), "")
            await self.request("PATCH", f"{pulls}/{number}", json={"title": title[len(prefix):].lstrip()})
        elif action == "comment":
            await self.request("POST", f"{self.repo}/issues/{number}/comments", json={"body": body})
        elif action in REVIEW_EVENTS:
            await self.request("POST", f"{pulls}/{number}/reviews", json={"event": REVIEW_EVENTS[action], "body": body})
        elif action == "merge":
            await self.request("POST", f"{pulls}/{number}/merge", json={"do": method})
        elif action == "update-branch":
            await self.request("POST", f"{pulls}/{number}/update", params={"style": "merge"})
        return {"message": ""}

    async def issues(self, view, number=0, state="open", search=""):
        if view == "list":
            params = {"type": "issues", "state": state, "limit": 50}
            if search.strip():
                params["q"] = search.strip()
            items = await self.request("GET", f"{self.repo}/issues", params=params)
            return {"items": [self.issue(issue) for issue in items], "search": search.strip()}
        issue, comments = await asyncio.gather(
            self.request("GET", f"{self.repo}/issues/{number}"),
            self.request("GET", f"{self.repo}/issues/{number}/comments"),
        )
        return {
            **self.issue(issue),
            "body": issue.get("body") or "",
            "createdAt": issue.get("created_at"),
            "comments": [self.comment(comment) for comment in comments],
        }

    async def issue_action(self, action, number=0, title="", body="", reason="completed"):
        issues = f"{self.repo}/issues"
        if action == "create":
            await self.request("POST", issues, json={"title": title, "body": body})
        elif action == "edit":
            await self.request("PATCH", f"{issues}/{number}", json={"title": title, "body": body})
        elif action == "comment" or (action in ("close", "reopen") and body.strip()):
            await self.request("POST", f"{issues}/{number}/comments", json={"body": body})
        # Gitea has no close reason, so `reason` is not sent.
        if action in ("close", "reopen"):
            await self.request("PATCH", f"{issues}/{number}", json={"state": "closed" if action == "close" else "open"})
        return {"message": ""}
