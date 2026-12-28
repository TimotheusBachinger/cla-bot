#!/usr/bin/env python3
"""CLA check for pull requests, without the pull_request_target trigger.

Called by the reusable workflow .github/workflows/cla-check.yml. It runs in
the base repository (workflow_run, issue_comment or schedule) and never
checks out or executes code of a pull request: everything about the pull
request is read through the GitHub API.

It keeps the behaviour of contributor-assistant/github-action, which it
replaces:
- One user per commit: the GitHub user of the commit author, else of the
  committer, else the author's name (an "unknown" user without a GitHub
  account, who can't sign).
- A user is signed if their GitHub user id is in the signature file. The
  repository and pull request an entry was recorded for don't matter.
- On every run, all comments of the pull request are scanned for the sign
  phrase (trimmed, case-insensitive); unsigned committers who posted it are
  appended to the signature file.
- Allowlist patterns are matched against the login; "*" matches anything and
  the pattern is not anchored, so "bot*" also matches "dependabot[bot]".
- Closed pull requests get their conversation locked.

The result is a commit status (context "CLA") on the head commit of the pull
request and one bot comment, which is updated instead of re-posted.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, Protocol

STATUS_CONTEXT = "CLA"
COMMENT_MARKER = "<!-- cla-check -->"
OLD_COMMENT_SIGNATURE = "CLA Assistant Lite bot"
ACTIONS_BOT_LOGIN = "github-actions[bot]"
ACTIONS_BOT_ID = 41898282
SWEEP_WINDOW = datetime.timedelta(hours=25)
MAX_WRITE_ATTEMPTS = 5


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class SignatureStoreError(Exception):
    """The signature file can't be read with the given token."""


class Api(Protocol):
    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any: ...

    def paginate(self, path: str) -> Iterator[Any]: ...


class GitHubApi:
    """Minimal GitHub REST client: one token, JSON in and out, Link pagination."""

    def __init__(self, base_url: str, token: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token

    def _open(
        self, method: str, url: str, body: Mapping[str, Any] | None
    ) -> tuple[Any, Mapping[str, str]]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Authorization", f"Bearer {self._token}")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                headers = dict(response.headers.items())
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, e.read().decode(errors="replace")[:500]) from e
        return (json.loads(raw) if raw else None), headers

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        return self._open(method, f"{self._base_url}{path}", body)[0]

    def paginate(self, path: str) -> Iterator[Any]:
        sep = "&" if "?" in path else "?"
        url: str | None = f"{self._base_url}{path}{sep}per_page=100"
        while url:
            page, headers = self._open("GET", url, None)
            yield from page
            url = _next_link(headers.get("Link", ""))


def _next_link(link_header: str) -> str | None:
    for part in link_header.split(","):
        if m := re.match(r'\s*<([^>]+)>;\s*rel="next"', part):
            return m.group(1)
    return None


@dataclasses.dataclass(frozen=True)
class Config:
    repository: str  # owner/name of the base repository
    sign_comment: str
    document_url: str
    signatures_repository: str
    signatures_branch: str
    signatures_path: str
    allowlist: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Committer:
    name: str  # login, or the git author name for unknown users
    id: int | None  # GitHub user id; None for users without a GitHub account


@dataclasses.dataclass
class SignatureStore:
    entries: list[dict[str, Any]]
    sha: str

    def signed_ids(self) -> set[int]:
        return {e["id"] for e in self.entries if isinstance(e.get("id"), int)}


@dataclasses.dataclass(frozen=True)
class Result:
    signed: tuple[Committer, ...]
    not_signed: tuple[Committer, ...]

    @property
    def unknown(self) -> tuple[Committer, ...]:
        return tuple(c for c in self.not_signed if c.id is None)

    @property
    def all_signed(self) -> bool:
        return not self.not_signed


# --- committers and allowlist -------------------------------------------------


def is_allowlisted(login: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        pattern = pattern.strip()
        if not pattern:
            continue
        if "*" in pattern:
            regex = ".*".join(re.escape(p) for p in pattern.split("*"))
            if re.search(regex, login):
                return True
        elif pattern == login:
            return True
    return False


def committers_from_commits(
    commits: Iterable[Mapping[str, Any]], allowlist: Sequence[str]
) -> list[Committer]:
    committers: dict[str, Committer] = {}
    for commit in commits:
        user = commit.get("author") or commit.get("committer")
        if user:
            committer = Committer(name=user["login"], id=user["id"])
        else:
            git_author = commit["commit"].get("author") or commit["commit"].get("committer") or {}
            committer = Committer(name=git_author.get("name") or "unknown", id=None)
        if committer.id == ACTIONS_BOT_ID or committer.name in committers:
            continue
        if is_allowlisted(committer.name, allowlist):
            continue
        committers[committer.name] = committer
    return list(committers.values())


# --- signature store ---------------------------------------------------------


def read_store(api: Api, config: Config) -> SignatureStore:
    path = urllib.parse.quote(config.signatures_path)
    ref = urllib.parse.quote(config.signatures_branch)
    try:
        data = api.request(
            "GET", f"/repos/{config.signatures_repository}/contents/{path}?ref={ref}"
        )
    except ApiError as e:
        hints = {
            401: "the cla-token is not a valid GitHub token (expired, revoked or mistyped)",
            403: "the cla-token lacks access (it needs contents read and write)",
            404: "the repository, branch or file doesn't exist, or the cla-token can't see it",
        }
        if e.status not in hints:
            raise
        raise SignatureStoreError(
            f"Can't read {config.signatures_path} on {config.signatures_branch} of"
            f" {config.signatures_repository}: {hints[e.status]} (HTTP {e.status})."
        ) from e
    content = json.loads(base64.b64decode(data["content"]))
    return SignatureStore(entries=list(content["signedContributors"]), sha=data["sha"])


def write_store(api: Api, config: Config, store: SignatureStore, message: str) -> None:
    content = json.dumps({"signedContributors": store.entries}, indent=2)
    path = urllib.parse.quote(config.signatures_path)
    api.request(
        "PUT",
        f"/repos/{config.signatures_repository}/contents/{path}",
        {
            "message": message,
            "content": base64.b64encode(content.encode()).decode(),
            "sha": store.sha,
            "branch": config.signatures_branch,
        },
    )


def sign_comments(
    comments: Iterable[Mapping[str, Any]], sign_comment: str
) -> dict[int, Mapping[str, Any]]:
    """The first sign comment of each user, by user id."""
    phrase = sign_comment.strip().lower()
    by_user: dict[int, Mapping[str, Any]] = {}
    for comment in comments:
        user = comment.get("user") or {}
        if user.get("login") == ACTIONS_BOT_LOGIN or not isinstance(user.get("id"), int):
            continue
        if (comment.get("body") or "").strip().lower() == phrase:
            by_user.setdefault(user["id"], comment)
    return by_user


def new_signatures(
    committers: Iterable[Committer],
    signed_ids: set[int],
    signatures: Mapping[int, Mapping[str, Any]],
    repo_id: int,
    pr_number: int,
) -> list[dict[str, Any]]:
    entries = []
    for committer in committers:
        if committer.id is None or committer.id in signed_ids:
            continue
        if (comment := signatures.get(committer.id)) is None:
            continue
        entries.append(
            {
                "name": comment["user"]["login"],
                "id": committer.id,
                "comment_id": comment["id"],
                "created_at": comment["created_at"],
                "repoId": repo_id,
                "pullRequestNo": pr_number,
            }
        )
    return entries


def record_signatures(
    cla_api: Api,
    config: Config,
    committers: Sequence[Committer],
    signatures: Mapping[int, Mapping[str, Any]],
    repo_id: int,
    pr_number: int,
    store: SignatureStore,
) -> SignatureStore:
    """Append new signatures; on a conflicting concurrent write, re-read and retry."""
    for attempt in range(1, MAX_WRITE_ATTEMPTS + 1):
        entries = new_signatures(committers, store.signed_ids(), signatures, repo_id, pr_number)
        if not entries:
            return store
        logins = ", ".join(f"@{e['name']}" for e in entries)
        message = f"Checkmk CLA: {logins} signed the CLA in {config.repository}#{pr_number}"
        if len(entries) == 1:
            message = f"Checkmk CLA: {logins} has signed the CLA in {config.repository}#{pr_number}"
        updated = SignatureStore(entries=[*store.entries, *entries], sha=store.sha)
        try:
            write_store(cla_api, config, updated, message)
        except ApiError as e:
            if e.status not in (409, 422) or attempt == MAX_WRITE_ATTEMPTS:
                raise
            print(f"Signature file changed concurrently ({e.status}), retrying.")
            store = read_store(cla_api, config)
            continue
        print(f"Recorded signature(s) of {logins}.")
        return read_store(cla_api, config)
    return store


# --- pull request resolution -------------------------------------------------


def resolve_pr(
    api: Api, repository: str, event_name: str, event: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The pull request an event is about, using only GitHub's event metadata."""
    if event_name == "issue_comment":
        issue = event["issue"]
        if "pull_request" not in issue:
            return None
        found: Mapping[str, Any] = api.request(
            "GET", f"/repos/{repository}/pulls/{issue['number']}"
        )
        return found

    if event_name == "workflow_run":
        run = event["workflow_run"]
        head_repo = run.get("head_repository")
        if not head_repo or not run.get("head_branch"):
            return None
        head = urllib.parse.quote(f"{head_repo['owner']['login']}:{run['head_branch']}")
        candidate: Mapping[str, Any]
        for candidate in api.paginate(f"/repos/{repository}/pulls?state=all&head={head}"):
            # The branch may have moved on since the run; only take the exact commit.
            if candidate["head"]["sha"] == run["head_sha"]:
                matching: Mapping[str, Any] = candidate
                return matching
        return None

    raise ValueError(f"unsupported event: {event_name}")


def recent_prs(
    api: Api, repository: str, state: str, now: datetime.datetime
) -> Iterator[Mapping[str, Any]]:
    path = f"/repos/{repository}/pulls?state={state}&sort=updated&direction=desc"
    for pr in api.paginate(path):
        if now - _parse_time(pr["updated_at"]) > SWEEP_WINDOW:
            return
        yield pr


def _parse_time(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- reporting ---------------------------------------------------------------


def _escape(text: str) -> str:
    """Neutralize markdown and mentions in names taken from git metadata."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~@])", r"\\\1", text)


def render_comment(result: Result, config: Config) -> str:
    if result.all_signed:
        return f"{COMMENT_MARKER}\nAll contributors have signed the CLA. ✍️ ✅"
    total = len(result.signed) + len(result.not_signed)
    you = "you all" if total > 1 else "you"
    lines = [
        COMMENT_MARKER,
        "Thank you for your submission, we really appreciate it. Like many open-source"
        f" projects, we ask that {you} sign our"
        f" [Contributor License Agreement]({config.document_url}) before we can accept"
        " your contribution. You can sign the CLA by posting a comment on this pull"
        " request with exactly this text:",
        "",
        "```",
        config.sign_comment,
        "```",
        "",
    ]
    if total > 1:
        lines.append(f"**{len(result.signed)}** out of **{total}** committers have signed the CLA.")
        lines += [f"- :white_check_mark: {c.name}" for c in result.signed]
        lines += [f"- :x: @{c.name}" for c in result.not_signed if c.id is not None]
        lines += [f"- :x: {_escape(c.name)}" for c in result.unknown]
        lines.append("")
    if result.unknown:
        names = ", ".join(_escape(c.name) for c in result.unknown)
        lines.append(
            f"**{names}** {'seem' if len(result.unknown) > 1 else 'seems'} not to be a GitHub"
            " user. You need a GitHub account to sign the CLA. If you already have one,"
            " [add the email address used for this commit to your account]"
            "(https://docs.github.com/articles/why-are-my-commits-linked-to-the-wrong-user)."
        )
        lines.append("")
    lines.append("<sub>You can run this check again by commenting **recheck**.</sub>")
    return "\n".join(lines)


def find_bot_comment(comments: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for comment in comments:
        if (comment.get("user") or {}).get("login") != ACTIONS_BOT_LOGIN:
            continue
        body = comment.get("body") or ""
        if COMMENT_MARKER in body or OLD_COMMENT_SIGNATURE in body:
            return comment
    return None


def update_comment(
    api: Api,
    repository: str,
    pr_number: int,
    comments: Sequence[Mapping[str, Any]],
    body: str,
    all_signed: bool,
) -> None:
    existing = find_bot_comment(comments)
    if existing is None:
        if all_signed:
            return  # nothing to tell
        api.request("POST", f"/repos/{repository}/issues/{pr_number}/comments", {"body": body})
    elif existing.get("body") != body:
        api.request(
            "PATCH", f"/repos/{repository}/issues/comments/{existing['id']}", {"body": body}
        )


def set_status(api: Api, repository: str, sha: str, result: Result) -> None:
    if result.all_signed:
        state, description = "success", "All committers have signed the CLA."
    else:
        state = "failure"
        description = f"{len(result.not_signed)} committer(s) still have to sign the CLA."
    combined = api.request("GET", f"/repos/{repository}/commits/{sha}/status")
    for status in combined.get("statuses", []):
        if status["context"] == STATUS_CONTEXT:
            if status["state"] == state and status.get("description") == description:
                return
            break
    api.request(
        "POST",
        f"/repos/{repository}/statuses/{sha}",
        {"state": state, "context": STATUS_CONTEXT, "description": description},
    )


# --- modes -------------------------------------------------------------------


def check_pr(
    api: Api,
    cla_api: Api,
    config: Config,
    repo_id: int,
    pr: Mapping[str, Any],
    store: SignatureStore,
) -> SignatureStore:
    number = pr["number"]
    if pr["state"] != "open":
        print(f"#{number} is {pr['state']}, nothing to check.")
        return store
    commits = list(api.paginate(f"/repos/{config.repository}/pulls/{number}/commits"))
    committers = committers_from_commits(commits, config.allowlist)
    comments = list(api.paginate(f"/repos/{config.repository}/issues/{number}/comments"))
    signatures = sign_comments(comments, config.sign_comment)
    store = record_signatures(cla_api, config, committers, signatures, repo_id, number, store)
    signed_ids = store.signed_ids()
    result = Result(
        signed=tuple(c for c in committers if c.id in signed_ids),
        not_signed=tuple(c for c in committers if c.id not in signed_ids),
    )
    update_comment(
        api, config.repository, number, comments, render_comment(result, config), result.all_signed
    )
    set_status(api, config.repository, pr["head"]["sha"], result)
    print(
        f"#{number}: {len(result.signed)} signed, {len(result.not_signed)} not signed"
        + (f" ({', '.join(c.name for c in result.not_signed)})" if result.not_signed else "")
    )
    return store


def lock_pr(api: Api, repository: str, pr: Mapping[str, Any]) -> None:
    number = pr["number"]
    if pr["state"] != "closed" or pr.get("locked"):
        return
    try:
        api.request("PUT", f"/repos/{repository}/issues/{number}/lock", {})
    except ApiError as e:
        # Like the old action: locking is a courtesy, not worth a red run.
        print(f"::warning::Could not lock #{number}: {e}")
        return
    print(f"Locked #{number}.")


def run(
    mode: str,
    event_name: str,
    event: Mapping[str, Any],
    config: Config,
    api: Api,
    cla_api: Api,
    now: datetime.datetime,
) -> None:
    repo_id = event["repository"]["id"]
    if mode == "sweep":
        store = read_store(cla_api, config)
        for open_pr in recent_prs(api, config.repository, "open", now):
            store = check_pr(api, cla_api, config, repo_id, open_pr, store)
        for closed_pr in recent_prs(api, config.repository, "closed", now):
            lock_pr(api, config.repository, closed_pr)
        return

    pr = resolve_pr(api, config.repository, event_name, event)
    if pr is None:
        print(f"No pull request found for this {event_name} event.")
        return
    if mode == "lock":
        lock_pr(api, config.repository, pr)
    elif mode == "check":
        check_pr(api, cla_api, config, repo_id, pr, read_store(cla_api, config))
    else:
        raise ValueError(f"unsupported mode: {mode}")


def main() -> int:
    env = os.environ
    if not env.get("CLA_TOKEN"):
        print(
            "::error::The cla-token input is empty. Store a GitHub token with contents read"
            " and write on the signatures repository as a secret and pass it as cla-token."
        )
        return 1
    config = Config(
        repository=env["GITHUB_REPOSITORY"],
        sign_comment=env["CLA_SIGN_COMMENT"],
        document_url=env["CLA_DOCUMENT_URL"],
        signatures_repository=env["CLA_SIGNATURES_REPOSITORY"],
        signatures_branch=env["CLA_SIGNATURES_BRANCH"],
        signatures_path=env["CLA_SIGNATURES_PATH"],
        allowlist=tuple(p for p in env.get("CLA_ALLOWLIST", "").split(",") if p.strip()),
    )
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        event = json.load(f)
    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    try:
        run(
            mode=env["CLA_MODE"],
            event_name=env["GITHUB_EVENT_NAME"],
            event=event,
            config=config,
            api=GitHubApi(api_url, env["GITHUB_TOKEN"]),
            cla_api=GitHubApi(api_url, env["CLA_TOKEN"]),
            now=datetime.datetime.now(datetime.UTC),
        )
    except SignatureStoreError as e:
        print(f"::error::{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
