# Release note fragments

Each user-visible change adds a small Markdown file in `changelog.d/` instead of editing [CHANGELOG.md](../CHANGELOG.md) directly. When a release pull request is prepared, Towncrier compiles these files into `CHANGELOG.md`, removes them, and updates the release pull request description.

## Add a fragment

Create a file named `<issue-or-slug>.<type>.md` in `changelog.d/`, or run:

```bash
.venv/bin/towncrier create <issue-or-slug>.<type>.md
```

For example: `changelog.d/1075.fixed.md` or `changelog.d/journal-rotation.added.md`.

### Fragment types

| Suffix | Section in `CHANGELOG.md` | Required PR title prefix |
| --- | --- | --- |
| `highlight` | `Highlights` | Any (optional release summary) |
| `breaking` | `Changed` (prefixed with `**Breaking:**`) | Include `!` (such as `feat!:` or `fix!:`) |
| `added` | `Added` | `feat:` (or `!`) |
| `changed` | `Changed` | `feat:`, `fix:`, or `perf:` |
| `deprecated` | `Deprecated` | `feat:` or `fix:` |
| `removed` | `Removed` | Include `!` if breaking |
| `security` | `Security` | `fix:` or `feat:` (include `!` if breaking) |
| `fixed` | `Fixed` | `fix:` or `perf:` |

## Writing notes

Follow the [documentation style guide](../docs/contribute/style-guide.md#writing-for-humans):

- Write one or two concrete sentences in a single paragraph per fragment describing what changed for operators or users. Blank lines split a fragment into an un-bulleted paragraph in Towncrier, so put distinct changes in separate fragment files.
- Name exact flags, settings, HTTP statuses, defaults, and required upgrade steps.
- Use active voice with real actors (`the router`, `narwhal`, `the controller`).
- Leave out issue or pull request numbers and internal CI or refactoring details.
- For a breaking change, use `.breaking.md` so Towncrier adds the `**Breaking:**` prefix automatically. For a breaking security or removal change, start the note with `**Breaking:**` and include `!` in the PR title.
- Use `.highlight.md` sparingly for one-line top-level release highlights. When a release includes highlights, the GitHub release and release PR show `Highlights` and any `Breaking changes` on top with the remaining sections collapsed under `Full changelog`, while `CHANGELOG.md` keeps the full expanded sections.

## Preview the next release

Run:

```bash
make release-notes
```
