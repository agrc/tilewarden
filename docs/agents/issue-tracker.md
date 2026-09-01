# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues in `agrc/tilewarden`. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --repo agrc/tilewarden --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --repo agrc/tilewarden --comments`, filtering comments by `jq` and also fetching labels.
- **List issues**: `gh issue list --repo agrc/tilewarden --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --repo agrc/tilewarden --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --repo agrc/tilewarden --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --repo agrc/tilewarden --comment "..."`

When a skill says to publish to the issue tracker, create a GitHub issue. When it says to fetch the relevant ticket, run `gh issue view <number> --repo agrc/tilewarden --comments`.

## Pull requests as a triage surface

**PRs as a request surface: no.**