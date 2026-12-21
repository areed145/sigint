# Sigint

## Guiding principle

Sigint owns behavior over time (what's normal, what changed, why, and what comes next), and nothing about
what things are or what anyone does about it.

Before adding a capability, place it with the test in `docs/explanation/scope.md`:
measurements belong to the historian, identity and relationships to the asset/identity layer, decisions and
actions downstream. Sigint may infer relationships from behavior only as evidence or suggestions, and may write
back only its own outputs, never measurements or setpoints.

## Ops OS

Sigint is one of the seven pieces of Ops OS: Lattice (identity), Relay (messages), Sigint (behavior), Dispatch (work),
Helm (control), Seer (reasoning and lessons) and Conn (one screen). The pieces talk over HTTP, MCP and Relay, never by
importing each other's code. Lattice ids are the only keys they share.

The architecture, with the subjects each piece publishes and what is built or planned, is
https://areed145.github.io/relay/ops-os/ (source: `docs/ops-os.md` in the relay repo).
Keep it current when a link between pieces changes.

How every piece is built (repo layout, stack, APIs, messages, data, UI, security, observability, testing and
releases) is https://areed145.github.io/relay/conventions/ (source: `docs/conventions.md` in the relay repo). Follow
it in new code, fix a gap when you touch it, and change the page before changing a convention. Relay's
`tools/check_conventions.py` reports what each repo is missing.

Every domain word, with the piece that owns it, its class or schema name, its subjects and the words not to use, is
in the glossary at https://areed145.github.io/relay/ops-os/glossary/ (source: `docs/ops-os/glossary.md` in the
relay repo). Name classes, fields, subjects and screens from it, and add a row in the same pull request when you need
a new word.

Sigint's findings are what Dispatch turns into cases, Conn shows as alerts and Seer reasons over. They are meant to
travel on Relay as `sigint.<site>.alert.*` (planned, not built yet; today they leave through sinks). Lattice is to
hold the asset hierarchy Sigint reads (today PI AF or a CSV). Sigint never changes equipment: a setpoint change is a
Helm request that a person or Dispatch makes.

Keep the "Part of Ops OS" section in `README.md` and `docs/index.md` the same in all seven repos, apart from which row
is this one.

## Working here

This section is the same in all seven repos; `relay/tools/sync_devkit.py` writes it, so change it there. The rest is
in the [conventions](https://areed145.github.io/relay/conventions/).

- **Setup.** The dev container, or `make install`. Clone the seven repos side by side to work across them.
- **Commands.** `make check` (lint, types, tests, docs), `make fix`, `make demo`, `make conventions`. Skills:
  `/check`, `/ship`, `/release`, `/add-route`, `/add-subject`, `/new-plugin`. Hooks run ruff after each edit and
  block a commit that fails ruff, mypy or pytest.
- **Work from an issue.** Every change has a GitHub issue, and each pull request fixes one issue in one repo and
  says `Fixes areed145/relay#N`. Cross-piece work is in Relay's repo, by phase milestone; one piece's work is in its
  own repo. File what you find as an issue with a type and a priority rather than fixing it on the side, and keep no
  other list. Drill-found bugs come before new features. See *Work tracking* in the conventions.
- **Definition of done.** For a bug, a test or drill check that failed first; `make check` passes; a change to how
  pieces work together keeps all five drills in `relay/drill/` passing; reference docs cover any changed route, MCP
  tool, command or config key; `CHANGELOG.md` has a line under Unreleased; `make conventions` shows nothing new; a
  changed link between pieces is in Relay's `docs/ops-os.md`; a settled design choice has a decision record. Never
  skip a test to get green, and never merge without a review from someone who didn't write the change.
