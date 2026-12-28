# cla-bot

A CLA check for pull requests that works without the `pull_request_target`
trigger, also for pull requests from forks. It replaces the archived
[contributor-assistant/github-action](https://github.com/contributor-assistant/github-action)
and keeps its signature file format, so existing signatures stay valid.

## How it works

A repository uses three small workflows:

| Workflow | Trigger | Runs in | Does |
|---|---|---|---|
| `cla-trigger.yml` (`CLA Trigger`) | `pull_request`: opened, synchronize, reopened | PR context, no secrets | nothing; produces a run for `workflow_run` |
| `cla-closed-trigger.yml` (`CLA Closed Trigger`) | `pull_request`: closed | PR context, no secrets | nothing; produces a run for `workflow_run` |
| `cla.yml` | `workflow_run` of both, `issue_comment`, `schedule` | base repository, default branch | runs this action |

The action:

- finds the pull request from GitHub's event metadata, never from artifacts.
  `workflow_run.pull_requests` is empty for fork PRs, so it looks up open and
  closed PRs by head owner and branch and takes the one with the exact head
  commit;
- determines one user per commit (author's GitHub account, else committer's,
  else "unknown"), minus the allowlist and `github-actions[bot]`;
- scans all PR comments for the sign phrase and appends unsigned committers who
  posted it to the signature file. Concurrent writes are retried on the
  contents API's sha conflict;
- sets the commit status `CLA` on the PR head commit and keeps one bot comment
  up to date (it also takes over the old action's comment);
- locks the conversation of closed pull requests (mode `lock`), like the old
  action did after every close;
- in mode `sweep`, checks open PRs and locks closed PRs updated in the last 25
  hours, as a fallback for runs that didn't happen (e.g. first-time
  contributors waiting for approval).

It never checks out or runs code of a pull request.

## Usage

`cla.yml` in the calling repository:

```yaml
name: CLA Assistant
on:
  workflow_run:
    workflows: [CLA Trigger, CLA Closed Trigger]
    types: [completed]
  issue_comment:
    types: [created]
  schedule:
    - cron: '17 * * * *'
permissions:
  contents: read
  pull-requests: write
  statuses: write
jobs:
  cla:
    if: >-
      github.event_name != 'issue_comment' || (github.event.issue.pull_request &&
      (github.event.comment.body == 'recheck' || github.event.comment.body == '<sign phrase>'))
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: Checkmk/cla-bot@<full commit sha>
        with:
          mode: >-
            ${{ github.event_name == 'schedule' && 'sweep' ||
                github.event.workflow_run.name == 'CLA Closed Trigger' && 'lock' || 'check' }}
          sign-comment: '<sign phrase>'
          document-url: 'https://github.com/Checkmk/checkmk/blob/master/doc/cla/cla.md'
          signatures-repository: 'Checkmk/cla'
          allowlist: 'bot*'
          cla-token: ${{ secrets.PERSONAL_ACCESS_TOKEN_FOR_CLA }}
```

Always pin the action to a full commit SHA. The `CLA` status is what branch
protection should require.

### Inputs

| Input | Default | Meaning |
|---|---|---|
| `mode` | (required) | `check`, `lock` or `sweep` |
| `sign-comment` | (required) | exact comment that signs (compared trimmed, case-insensitive) |
| `document-url` | (required) | link to the CLA in the bot comment |
| `signatures-repository` | (required) | `owner/name` of the signature store |
| `signatures-branch` | `main` | branch of the signature file (must not be protected) |
| `signatures-path` | `signatures/version1/cla.json` | path of the signature file |
| `allowlist` | `""` | comma-separated login patterns; `*` matches anything, not anchored |
| `cla-token` | (required) | token with contents read and write on the signature repository only |
| `github-token` | `github.token` | token for statuses, comments and locking in the calling repository |

### Signature file

```json
{"signedContributors": [{"name": "login", "id": 123, "comment_id": 456,
  "created_at": "2026-01-01T00:00:00Z", "repoId": 789, "pullRequestNo": 1}]}
```

A user counts as signed if their GitHub user `id` is in the file, regardless
of `repoId`, `pullRequestNo` or a later change of login.

## Development

```sh
python3 -m unittest discover -s tests -v
```

No dependencies besides the Python standard library (3.12 or newer, as on
`ubuntu-latest`).
