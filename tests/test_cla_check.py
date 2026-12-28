import base64
import datetime
import json
import sys
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cla_check as cc  # noqa: E402

REPO = "Checkmk/example"
SIG_REPO = "Checkmk/cla"
SIG_PATH = "signatures/version1/cla.json"
SIGN = (
    "I have read the CLA Document and I hereby sign the CLA"
    " or my organization already has a signed CLA."
)
NOW = datetime.datetime(2026, 12, 28, 12, 0, tzinfo=datetime.UTC)

CONFIG = cc.Config(
    repository=REPO,
    sign_comment=SIGN,
    document_url="https://example.com/cla.md",
    signatures_repository=SIG_REPO,
    signatures_branch="main",
    signatures_path=SIG_PATH,
    allowlist=("bot*",),
)


class FakeApi:
    """Answers from canned responses and records every write."""

    def __init__(self) -> None:
        self.responses: dict[tuple[str, str], Any] = {}
        self.pages: dict[str, list[Any]] = {}
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []
        self.errors: dict[tuple[str, str], list[cc.ApiError]] = {}

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        self.calls.append((method, path, body))
        if errors := self.errors.get((method, path)):
            raise errors.pop(0)
        response = self.responses.get((method, path))
        return response(body) if callable(response) else response

    def paginate(self, path: str) -> Iterator[Any]:
        yield from self.pages.get(path, [])

    def writes(self, method: str) -> list[tuple[str, Mapping[str, Any] | None]]:
        return [(p, b) for m, p, b in self.calls if m == method]


class FakeSignatureRepo(FakeApi):
    """A signature file that changes with every successful PUT."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        super().__init__()
        self.entries = entries
        self.version = 1
        path = f"/repos/{SIG_REPO}/contents/{SIG_PATH}"
        self.responses[("GET", f"{path}?ref=main")] = lambda _body: self._content()
        self.responses[("PUT", path)] = self._put

    def _content(self) -> dict[str, Any]:
        raw = json.dumps({"signedContributors": self.entries}).encode()
        return {"content": base64.b64encode(raw).decode(), "sha": f"sha{self.version}"}

    def _put(self, body: Mapping[str, Any]) -> None:
        if body["sha"] != f"sha{self.version}":
            raise cc.ApiError(409, "sha mismatch")
        self.entries = json.loads(base64.b64decode(body["content"]))["signedContributors"]
        self.version += 1


def user(login: str, id_: int) -> dict[str, Any]:
    return {"login": login, "id": id_}


def commit(
    author: dict[str, Any] | None, committer: dict[str, Any] | None = None, name: str = "x"
) -> dict[str, Any]:
    return {"author": author, "committer": committer, "commit": {"author": {"name": name}}}


def comment(id_: int, author: dict[str, Any], body: str) -> dict[str, Any]:
    return {"id": id_, "user": author, "body": body, "created_at": "2026-12-28T10:00:00Z"}


def entry(login: str, id_: int) -> dict[str, Any]:
    return {
        "name": login,
        "id": id_,
        "comment_id": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "repoId": 999,
        "pullRequestNo": 1,
    }


def pr(number: int = 7, state: str = "open", sha: str = "abc", **extra: Any) -> dict[str, Any]:
    return {"number": number, "state": state, "head": {"sha": sha}, "locked": False, **extra}


def github_with_pr(
    commits: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    statuses: list[dict[str, Any]] | None = None,
) -> FakeApi:
    api = FakeApi()
    api.pages[f"/repos/{REPO}/pulls/7/commits"] = commits
    api.pages[f"/repos/{REPO}/issues/7/comments"] = comments
    api.responses[("GET", f"/repos/{REPO}/commits/abc/status")] = {"statuses": statuses or []}
    return api


def statuses_posted(api: FakeApi) -> list[str]:
    return [
        b["state"]
        for p, b in api.writes("POST")
        if b is not None and p == f"/repos/{REPO}/statuses/abc"
    ]


class AllowlistTest(unittest.TestCase):
    def test_wildcard_is_not_anchored_so_app_bots_match(self) -> None:
        self.assertTrue(cc.is_allowlisted("dependabot[bot]", ["bot*"]))

    def test_plain_pattern_must_match_exactly(self) -> None:
        self.assertFalse(cc.is_allowlisted("alice2", ["alice"]))

    def test_unrelated_login_is_not_allowlisted(self) -> None:
        self.assertFalse(cc.is_allowlisted("alice", ["bot*"]))


class CommittersTest(unittest.TestCase):
    def test_author_account_is_preferred_over_committer(self) -> None:
        committers = cc.committers_from_commits([commit(user("alice", 1), user("bob", 2))], [])
        self.assertEqual(committers, [cc.Committer("alice", 1)])

    def test_committer_account_is_used_without_author_account(self) -> None:
        committers = cc.committers_from_commits([commit(None, user("bob", 2))], [])
        self.assertEqual(committers, [cc.Committer("bob", 2)])

    def test_commit_without_account_is_unknown(self) -> None:
        committers = cc.committers_from_commits([commit(None, None, name="Jane Doe")], [])
        self.assertEqual(committers, [cc.Committer("Jane Doe", None)])

    def test_each_user_is_listed_once(self) -> None:
        commits = [commit(user("alice", 1)), commit(user("alice", 1))]
        self.assertEqual(len(cc.committers_from_commits(commits, [])), 1)

    def test_github_actions_and_allowlisted_users_are_skipped(self) -> None:
        commits = [
            commit(user("github-actions[bot]", cc.ACTIONS_BOT_ID)),
            commit(user("renovate[bot]", 5)),
        ]
        self.assertEqual(cc.committers_from_commits(commits, ["bot*"]), [])


class SignCommentsTest(unittest.TestCase):
    def test_phrase_matches_trimmed_and_case_insensitive(self) -> None:
        found = cc.sign_comments([comment(10, user("alice", 1), f"  {SIGN.upper()}\n")], SIGN)
        self.assertEqual(list(found), [1])

    def test_other_text_does_not_sign(self) -> None:
        found = cc.sign_comments([comment(10, user("alice", 1), f"{SIGN} Thanks!")], SIGN)
        self.assertEqual(found, {})

    def test_bot_comments_never_sign(self) -> None:
        found = cc.sign_comments(
            [comment(10, user(cc.ACTIONS_BOT_LOGIN, cc.ACTIONS_BOT_ID), SIGN)], SIGN
        )
        self.assertEqual(found, {})


class ResolvePrTest(unittest.TestCase):
    def _workflow_run(self, head_sha: str) -> dict[str, Any]:
        return {
            "workflow_run": {
                "head_repository": {"owner": {"login": "contributor"}},
                "head_branch": "feature",
                "head_sha": head_sha,
                "pull_requests": [],  # always empty for pull requests from forks
            }
        }

    def test_fork_pr_is_found_by_head_owner_branch_and_commit(self) -> None:
        api = FakeApi()
        api.pages[f"/repos/{REPO}/pulls?state=all&head=contributor%3Afeature"] = [pr(sha="abc")]
        found = cc.resolve_pr(api, REPO, "workflow_run", self._workflow_run("abc"))
        assert found is not None
        self.assertEqual(found["number"], 7)

    def test_branch_that_moved_on_resolves_to_nothing(self) -> None:
        api = FakeApi()
        api.pages[f"/repos/{REPO}/pulls?state=all&head=contributor%3Afeature"] = [pr(sha="newer")]
        self.assertIsNone(cc.resolve_pr(api, REPO, "workflow_run", self._workflow_run("abc")))

    def test_comment_on_an_issue_resolves_to_nothing(self) -> None:
        event = {"issue": {"number": 3}}
        self.assertIsNone(cc.resolve_pr(FakeApi(), REPO, "issue_comment", event))


class CheckPrTest(unittest.TestCase):
    def _check(self, api: FakeApi, signatures: FakeSignatureRepo) -> None:
        cc.check_pr(api, signatures, CONFIG, 999, pr(), cc.read_store(signatures, CONFIG))

    def test_unsigned_committer_gets_failure_and_a_comment(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [])
        self._check(api, FakeSignatureRepo([]))
        self.assertEqual(statuses_posted(api), ["failure"])
        self.assertIn(f"/repos/{REPO}/issues/7/comments", [p for p, _ in api.writes("POST")])

    def test_existing_signature_from_another_repo_counts(self) -> None:
        api = github_with_pr([commit(user("alice-renamed", 1))], [])
        self._check(api, FakeSignatureRepo([entry("alice", 1)]))
        self.assertEqual(statuses_posted(api), ["success"])

    def test_all_signed_without_previous_comment_posts_no_comment(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [])
        self._check(api, FakeSignatureRepo([entry("alice", 1)]))
        self.assertNotIn(f"/repos/{REPO}/issues/7/comments", [p for p, _ in api.writes("POST")])

    def test_sign_comment_appends_entry_in_the_old_format(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [comment(55, user("alice", 1), SIGN)])
        signatures = FakeSignatureRepo([entry("old", 9)])
        self._check(api, signatures)
        self.assertEqual(
            signatures.entries[-1],
            {
                "name": "alice",
                "id": 1,
                "comment_id": 55,
                "created_at": "2026-12-28T10:00:00Z",
                "repoId": 999,
                "pullRequestNo": 7,
            },
        )

    def test_sign_comment_by_non_committer_is_not_recorded(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [comment(55, user("mallory", 66), SIGN)])
        signatures = FakeSignatureRepo([])
        self._check(api, signatures)
        self.assertEqual(signatures.entries, [])

    def test_concurrent_write_is_retried_without_losing_the_other_entry(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [comment(55, user("alice", 1), SIGN)])
        signatures = FakeSignatureRepo([])
        store = cc.read_store(signatures, CONFIG)
        signatures.entries = [entry("bob", 2)]  # someone else signed in between
        signatures.version += 1
        cc.check_pr(api, signatures, CONFIG, 999, pr(), store)
        self.assertEqual([e["id"] for e in signatures.entries], [2, 1])

    def test_unchanged_status_is_not_posted_again(self) -> None:
        current = {
            "context": "CLA",
            "state": "success",
            "description": "All committers have signed the CLA.",
        }
        api = github_with_pr([commit(user("alice", 1))], [], statuses=[current])
        self._check(api, FakeSignatureRepo([entry("alice", 1)]))
        self.assertEqual(statuses_posted(api), [])

    def test_comment_of_the_old_action_is_updated_in_place(self) -> None:
        old = comment(
            77, user(cc.ACTIONS_BOT_LOGIN, cc.ACTIONS_BOT_ID), "... CLA Assistant Lite bot ..."
        )
        api = github_with_pr([commit(user("alice", 1))], [old])
        self._check(api, FakeSignatureRepo([entry("alice", 1)]))
        self.assertEqual([p for p, _ in api.writes("PATCH")], [f"/repos/{REPO}/issues/comments/77"])

    def test_closed_pr_is_not_checked(self) -> None:
        api = github_with_pr([commit(user("alice", 1))], [])
        signatures = FakeSignatureRepo([])
        cc.check_pr(
            api, signatures, CONFIG, 999, pr(state="closed"), cc.read_store(signatures, CONFIG)
        )
        self.assertEqual(statuses_posted(api), [])


class RenderCommentTest(unittest.TestCase):
    def test_names_from_git_metadata_cannot_mention_or_link(self) -> None:
        result = cc.Result(
            signed=(), not_signed=(cc.Committer("@everyone [x](http://evil)", None),)
        )
        body = cc.render_comment(result, CONFIG)
        self.assertNotIn("@everyone", body.replace("\\@everyone", ""))
        self.assertNotIn("](http://evil)", body)


class SignatureStoreErrorTest(unittest.TestCase):
    def test_bad_token_gives_a_hint_instead_of_a_traceback(self) -> None:
        signatures = FakeSignatureRepo([])
        path = f"/repos/{SIG_REPO}/contents/{SIG_PATH}?ref=main"
        signatures.errors[("GET", path)] = [cc.ApiError(401, "Bad credentials")]
        with self.assertRaisesRegex(cc.SignatureStoreError, "not a valid GitHub token"):
            cc.read_store(signatures, CONFIG)


class LockTest(unittest.TestCase):
    def test_closed_pr_is_locked(self) -> None:
        api = FakeApi()
        cc.lock_pr(api, REPO, pr(state="closed"))
        self.assertEqual([p for p, _ in api.writes("PUT")], [f"/repos/{REPO}/issues/7/lock"])

    def test_already_locked_pr_is_left_alone(self) -> None:
        api = FakeApi()
        cc.lock_pr(api, REPO, pr(state="closed", locked=True))
        self.assertEqual(api.writes("PUT"), [])

    def test_failed_lock_does_not_fail_the_run(self) -> None:
        api = FakeApi()
        api.errors[("PUT", f"/repos/{REPO}/issues/7/lock")] = [cc.ApiError(403, "forbidden")]
        cc.lock_pr(api, REPO, pr(state="closed"))  # must not raise


class SweepTest(unittest.TestCase):
    def test_sweep_locks_recently_closed_prs_only(self) -> None:
        api = FakeApi()
        recent = pr(number=1, state="closed", updated_at="2026-12-28T06:00:00Z")
        old = pr(number=2, state="closed", updated_at="2026-12-20T06:00:00Z")
        api.pages[f"/repos/{REPO}/pulls?state=closed&sort=updated&direction=desc"] = [recent, old]
        event = {"repository": {"id": 999}}
        cc.run("sweep", "schedule", event, CONFIG, api, FakeSignatureRepo([]), NOW)
        self.assertEqual([p for p, _ in api.writes("PUT")], [f"/repos/{REPO}/issues/1/lock"])


if __name__ == "__main__":
    unittest.main()
