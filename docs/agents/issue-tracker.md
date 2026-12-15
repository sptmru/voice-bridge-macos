# Issue tracker

Use GitHub Issues for issues and specs in `sptmru/voice-bridge-macos`. Run `gh`
from this repository. Before creating an issue, check the target with
`gh repo view --json nameWithOwner`.

## Issue operations

- Create or publish a ticket with `gh issue create --title "<title>" --body-file <file>`.
- Fetch a ticket with `gh issue view <number> --json number,title,body,labels,comments`.
- List tickets with `gh issue list --state open --json number,title,body,labels,comments`.
  Use `--label` and `--state` to filter.
- Comment with `gh issue comment <number> --body-file <file>`.
- Apply or remove labels with `gh issue edit <number> --add-label "<label>"` or `--remove-label "<label>"`.
- To close a ticket with an explanation, post the comment first, then run `gh issue close <number>`.

## Sub-issues and dependencies

- Get an issue's numeric database ID with `gh api 'repos/{owner}/{repo}/issues/<number>' --jq .id`.
- Link a child to its parent with `gh api --method POST 'repos/{owner}/{repo}/issues/<parent>/sub_issues' -F sub_issue_id=<child-id>`.
  If sub-issues are unavailable, put `Part of #<parent>` in the child body.
- Add a blocker with `gh api --method POST 'repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by' -F issue_id=<blocker-id>`.
  If native dependencies are unavailable, put `Blocked by: #<number>` in the child body.
- List open blockers with `gh api --paginate 'repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by' --jq '.[] | select(.state == "open") | .number'`.
  A ticket is ready when every blocker is closed.

## Pull requests as a triage surface

**PRs as a request surface: no.**

If enabled, use `gh pr view`, `gh pr diff`, and `gh pr comment`, `edit`, or `close`
for external PRs. Find external PRs with
`gh api --paginate 'repos/{owner}/{repo}/pulls?state=open' --jq '.[] | select(.author_association | IN("OWNER","MEMBER","COLLABORATOR") | not)'`.
Issues and PRs share numbering. Use `gh pr view <number>` to check whether a
reference is a PR, then fall back to `gh issue view <number>`.

## Wayfinding

- Use an issue labeled `wayfinder:map` for Notes, Decisions so far, and Fog.
- Use sub-issues for tickets and label each `wayfinder:<type>`, where the type is
  `research`, `prototype`, `grilling`, or `task`. If sub-issues are unavailable,
  list tickets in the map's task list.
- List children in map order with `gh api --paginate 'repos/{owner}/{repo}/issues/<map>/sub_issues'`.
  Pick the first open, unassigned child with no open blockers. Use task-list order
  when the map uses a task list.
- Claim the ticket with `gh issue edit <number> --add-assignee @me`.
- Resolve it by posting the answer, closing the ticket, and adding a short note
  and ticket link under `## Decisions so far` in the map.
