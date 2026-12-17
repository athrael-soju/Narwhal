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

- Write one or two sentences (under 25 words each and 42 words total) in a single paragraph stating what changed for operators or users. Blank lines split a fragment in Towncrier, so put distinct changes in separate files.
- Name exact flags, settings, HTTP statuses, defaults, and upgrade steps. Repeat the setting name across split fragments (such as `.added.md` and `.changed.md`).
- Use active voice with real actors (`the router`, `narwhal`, `the role controller`), and write `decode engines` rather than `engines in the decode role`.
- Leave out issue or pull request numbers, internal helper formulas that belong in `docs/concepts/`, and CI or refactoring details.
- When an entry introduces or changes a documented guide, setting, or concept, link an existing phrase inline to `https://docs.narwhal-inference.com/<page>/#<anchor>`. Don't use relative paths (which break in `CHANGELOG.md` and on GitHub Releases) or append extra `See ...` sentences.
- For a breaking change, use `.breaking.md` so Towncrier adds the `**Breaking:**` prefix automatically. For a breaking security or removal change, start the note with `**Breaking:**` and include `!` in the PR title.
- Use `.highlight.md` sparingly (`a-<slug>.highlight.md`, `b-<slug>.highlight.md`, ...) for 2 to 4 top-level highlights opening with `**<Theme>:** `. Keep each highlight body under 30 words (45 with measured benchmarks) and leave multi-flag lists to `Full changelog`. When highlights exist, GitHub releases and release PRs show `Highlights` and `Breaking changes` above a collapsible `Full changelog`, while `CHANGELOG.md` stays expanded.

## Preview the next release

Run:

```bash
make release-notes
```
