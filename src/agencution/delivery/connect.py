from __future__ import annotations

import base64
import json
import time
import urllib.parse
import urllib.request
from typing import Any

from agencution.delivery.flow import Ticket
from agencution.delivery.git import Pull

REPLY_LIMIT = 20_000_000
PAGE = 50


class ConnectorError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        # Sample: The server sends 302 to another host. Raise ConnectorError. Send no token there.
        return None


class _Api:
    def __init__(self, url: str, authorization: str) -> None:
        # Sample: Permit https://jira.example and http://127.0.0.1:9000. Refuse http://jira.example.
        parts = urllib.parse.urlsplit(url)
        local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
        if parts.scheme != "https" and not local:
            raise ValueError("The connector needs https")
        self.url, self._authorization = url.rstrip("/"), authorization
        self._open = urllib.request.build_opener(_NoRedirect).open
        self.until = 0.0

    def call(self, method: str, path: str, body: Any = None) -> Any:
        # Sample: The server answers 500. Raise ConnectorError with the status and no token.
        # Sample: GitHub answers 429 with Retry-After 60. Send no request in the next 60 s.
        if (left := self.until - time.time()) > 0:
            raise ConnectorError(f"The server asks for a wait of {int(left) + 1} s")
        request = urllib.request.Request(  # noqa: S310
            self.url + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": self._authorization, "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "agencution"},
        )
        try:
            with self._open(request, timeout=30) as reply:
                data = reply.read(REPLY_LIMIT + 1)
        except OSError as error:
            code = getattr(error, "code", type(error).__name__)
            if code in (403, 429):
                self.until = time.time() + _wait(getattr(error, "headers", None) or {}, code)
            raise ConnectorError(f"{method} {path.split('?')[0]} failed: {code}") from None
        if len(data) > REPLY_LIMIT:
            raise ConnectorError(f"{method} {path.split('?')[0]} failed: the reply is too large")
        return json.loads(data) if data else None


def _wait(headers: Any, code: int) -> float:
    # Sample: Read Retry-After 60. Return 60. The limit is used and resets in 300 s. Return 300. A missing right gives 0.
    after, left, reset = (str(headers.get(n) or "") for n in ("Retry-After", "X-RateLimit-Remaining", "X-RateLimit-Reset"))
    if after.isdigit():
        return min(float(after), 3600)
    if left == "0" and reset.isdigit():
        return min(max(float(reset) - time.time(), 1), 3600)
    return 60 if code == 429 else 0


class JiraTickets:
    def __init__(self, url: str, email: str, token: str, done: str = "Done") -> None:
        # Sample: Connect to one Jira site. Close a ticket with the transition Done.
        text = base64.b64encode(f"{email}:{token}".encode()).decode()
        self._api, self.done = _Api(url, "Basic " + text), done

    def read(self, ticket_id: str) -> Ticket:
        # Sample: Read PAY-101. Return its summary and description.
        path = f"/rest/api/2/issue/{urllib.parse.quote(ticket_id, safe='')}?fields=summary,description"
        fields = self._api.call("GET", path)["fields"]
        return Ticket(ticket_id, fields["summary"], fields.get("description") or "")

    def close(self, ticket_id: str, key: str, text: str) -> None:
        # Sample: Close PAY-101 two times. Check one comment and one transition.
        root = f"/rest/api/2/issue/{urllib.parse.quote(ticket_id, safe='')}"
        mark = f"agencution:{key}"
        held = self._api.call("GET", root + "/comment?orderBy=-created&maxResults=100")["comments"]
        if not any(mark in str(c.get("body")) for c in held):
            self._api.call("POST", root + "/comment", {"body": f"{text}\n\n{mark}"})
        status = self._api.call("GET", root + "?fields=status")["fields"]["status"]
        if status["statusCategory"]["key"] == "done":
            return
        moves = self._api.call("GET", root + "/transitions")["transitions"]
        found = next((m["id"] for m in moves if m["name"] == self.done), None)
        if found is None:
            raise ConnectorError(f"The ticket has no transition {self.done}")
        self._api.call("POST", root + "/transitions", {"transition": {"id": found}})


class GitHubPulls:
    def __init__(self, repository: str, token: str, url: str = "https://api.github.com") -> None:
        # Sample: Connect to repository acme/pay.
        self.owner, _, self.name = repository.partition("/")
        self._api = _Api(url, "Bearer " + token)
        self._root = f"/repos/{urllib.parse.quote(self.owner)}/{urllib.parse.quote(self.name)}/pulls"

    def find(self, branch: str) -> Pull | None:
        # Sample: Branch agencution/pay-101 has a closed PR and an open PR. Return the open one. With none open, return the newest one.
        query = urllib.parse.urlencode({
            "head": f"{self.owner}:{branch}", "state": "all", "sort": "created", "direction": "desc"})
        found = self._api.call("GET", f"{self._root}?{query}")
        if not found:
            return None
        last = min(found, key=lambda pull: pull.get("state", "open") != "open")
        state = "merged" if last.get("merged_at") else str(last.get("state", "open"))
        return Pull(str(last["html_url"]), state, str(last["head"]["sha"]), str(last["base"]["ref"]),
                    str(last["merge_commit_sha"]) if state == "merged" else None)

    def create(self, branch: str, base: str, title: str, body: str) -> str:
        data = {"head": branch, "base": base, "title": title, "body": body}
        return str(self._api.call("POST", self._root, data)["html_url"])

    def check(self, commit: str, state: str, text: str) -> None:
        # Sample: Set C-2 to success. The PR of C-2 shows a green check with the name agencution.
        path = self._root.removesuffix("/pulls") + "/statuses/" + urllib.parse.quote(commit)
        self._api.call("POST", path, {"state": state, "context": "agencution", "description": text[:140]})


class GitHubTickets:
    def __init__(
        self, repository: str, token: str, url: str = "https://api.github.com", label: str = "agencution",
    ) -> None:
        # Sample: Connect to the issues of acme/pay. Ticket GH-7 is issue 7.
        owner, _, name = repository.partition("/")
        self._api, self.label = _Api(url, "Bearer " + token), label
        self._root = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}/issues"

    def _issue(self, ticket_id: str) -> tuple[str, Any]:
        # Sample: Read GH-7. Return its path and content. GH-8 is a pull request. Raise ConnectorError.
        number = ticket_id.removeprefix("GH-")
        if number == ticket_id or not (number.isascii() and number.isdigit()):
            raise ConnectorError("A GitHub ticket needs the form GH-7")
        path = f"{self._root}/{int(number)}"
        issue = self._api.call("GET", path)
        if "pull_request" in issue:
            raise ConnectorError("This number is a pull request")
        return path, issue

    def names(self) -> list[str]:
        # Sample: Issue 7 has the label agencution. Issue 9 has no label. Return GH-7.
        # Sample: 130 issues have the label. Read 3 pages. Return 130 names.
        names: list[str] = []
        for page in range(1, 41):
            query = urllib.parse.urlencode({
                "state": "open", "labels": self.label, "per_page": PAGE, "page": page,
                "sort": "created", "direction": "asc"})
            found = self._api.call("GET", f"{self._root}?{query}")
            names += [f"GH-{issue['number']}" for issue in found if "pull_request" not in issue]
            if len(found) < PAGE:
                break
        return names

    def read(self, ticket_id: str) -> Ticket:
        # Sample: Read GH-7 with an empty text. Return its title and an empty text.
        _, issue = self._issue(ticket_id)
        return Ticket(ticket_id, issue["title"], issue.get("body") or "")

    def close(self, ticket_id: str, key: str, text: str) -> bool:
        # Sample: Close GH-7 two times. Check one comment and a closed issue.
        # Sample: Priya opens GH-7 again after that. Return False and leave it open.
        path, issue = self._issue(ticket_id)
        mark = f"agencution:{key}"
        last = max(1, -(-int(issue.get("comments", 0)) // PAGE))
        held = [c for page in range(max(1, last - 1), last + 1)
                for c in self._api.call("GET", f"{path}/comments?per_page={PAGE}&page={page}")]
        known = any(mark in str(c.get("body")) for c in held)
        if known and issue["state"] == "open" and issue.get("state_reason") == "reopened":
            return False
        if not known:
            self._api.call("POST", path + "/comments", {"body": f"{text}\n\n{mark}"})
        if issue["state"] != "closed":
            self._api.call("PATCH", path, {"state": "closed", "state_reason": "completed"})
        return True
