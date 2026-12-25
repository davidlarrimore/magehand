# Rules for agents working on magehand

- This repo is **public**: never commit secrets, tokens, IP addresses, email
  addresses or other personal identifiers, not even in tests (use
  192.0.2.0/24 and example.com).
- One module, `src/magehand/cli.py`: stdlib plus PyYAML, Python 3.9+ (no
  `match`, no `X | Y` types).
- It reads and runs locally; it never deploys or changes the homelab's
  configuration. Keep every network call to GitHub and `*.lab`, with two
  scoped exceptions: `magehand login` and `api` talk to authentik's sign-in
  host (`MAGEHAND_AUTHENTIK`) for the app-API tokens, `mcp` to the same host to
  exchange a lab agent's token for its dev MCP server's (RFC 8693), and `magehand api`
  calls the app's own public production host when it is `exposure:
  external`, and for a Railway app its register names (`dev`, and `domain`
  once `live`; the lab's token goes to dev only). And one more: `magehand bucket` talks to the S3 endpoint the platform
  hands the app for *its own* bucket (R2 for dev and prod, the local
  Garage for `--env local`), because that is where the app's data is.
  `magehand db` runs the machine's own `cloudflared` and `psql`: the first
  opens a local port to the app's database through its Cloudflare tunnel
  (`db-APP[-dev].davidlarrimore.com`), the second reads it with a login
  OpenBao makes for that one command (homelab#1486). The login can only read,
  because Postgres gives it no right to write; magehand never judges the SQL
  for that. Both end with the command. A lab agent gets dev only.
  On a laptop nothing is installed for coding agents machine-wide
  (homelab#1422 step 5): `setup`, `upgrade` (only when it installs a new
  version, or the approvals were written by another one), `skill --install`
  and the session hook's `skill --refresh` (at most every 6 hours) run
  `claude plugin list` and, only to undo an older setup, `claude plugin
  disable homelab-dev@homelab --scope user` (never uninstall: the repos that
  enable it load its cached copy), and remove the skill folders an older
  magehand wrote in `~/.claude` and `~/.codex` (only those with its marker).
  A managed copy (the VM) installs no plugin and only copies the skills as
  files, for Claude Code and Codex.
  `agents sync` (and, quietly, `status`, `check`, `verify`, `new` and `rules`
  in an app, and the session hook in an app or a Designer project, asking
  GitHub at most every 6 hours) sets up one checkout by
  its kind (homelab#1422): it reads the kind's plugin from homelab-apps into
  `~/.cache/magehand/agents`, copies its skills (and an app's pinned design
  skills) into the checkout's `.agents/skills/`, an app's design skills for
  Claude Code into `.claude/skills/` and `.claude/agents/impeccable/`, with a
  block in the clone's `.git/info/exclude` (never a skill the repo pins in
  `skills-lock.json`), and where the repo's committed `.claude/settings.json`
  enables the plugin runs `claude plugin marketplace update|add` in that
  checkout and `list`, `install --scope user` or `update`, and `disable
  --scope user` from the home folder (one install per machine, off at user
  scope, so it loads only where a repo turns it on). It never writes a
  committed file. How each tool reads a project: `docs/coding-agent-files.md`;
  read it before changing what magehand writes for coding agents.
  `agents sync` (an app's, into its own cache; a managed copy's `setup`,
  `upgrade` and `skill --install` machine-wide) downloads the pinned design skills
  (homelab#832) from GitHub: Impeccable's release zip
  (`github.com/pbakaus/impeccable/releases`, served from GitHub's release
  storage) and frontend-design's files at a pinned commit of
  `anthropics/claude-plugins-official` (`raw.githubusercontent.com`, no
  token), each checked against its sha256 before anything is written; a pin
  change is a reviewed PR here. Impeccable's launcher later downloads its
  engine from the same releases and checks it against the skill's checksums
  (an engine already on the machine it runs unhashed).
  `verify` (and the pre-push hook) runs the platform's checks as CI does:
  pre-commit installs each pinned hook's tool from GitHub and PyPI into its
  own cache (`~/.cache/pre-commit`), pre-commit itself comes from PyPI by
  the config's hashes, and in a repo with JS/TS npm installs the config's
  hash-locked ESLint from the npm registry; all only on first use of a
  pinned version (homelab#611).
  `check --ui` runs CI's browser check in containers: the runtime pulls the
  Playwright and Postgres images build-app.yaml pins, and the Playwright
  container installs that pinned Playwright and PyYAML from PyPI and
  axe-core from npm (checked against the pinned SHA-256), as CI does. Its
  cluster calls are read-only `kubectl get` (`status`: dev's pods and Argo
  application), skipped without kubectl and by `--no-cluster`, with one
  exception: `release` (never `--dry-run`, never `status`) asks Sablier to
  wake a sleeping dev that has no record of running the commit, the same
  request opening the app makes, changing nothing but how long dev stays
  up (owner's decision, 2026-11-14). Its writes
  are `magehand new` (an app's repo on GitHub, and its platform setup: the
  bot with write, the approval ruleset and GitHub's security alerts (alerts only,
  never Dependabot's update PRs), and for a Railway app (`--host railway` or
  the register's host) the `production` branch ruleset, made true on any non-archived repo
  from the template; it never removes anything, edits an existing ruleset or
  changes visibility; and, in the repo's checkout only, the scaffold's missing
  files and AGENTS.md's platform rules, never overwriting another file), `magehand spec check|verify` (one comment,
  `/spec check` on an issue or `/spec verify` on a PR, which the homelab bot answers there; nothing in a repo where it doesn't answer), `magehand pr ready` (a green PR marked ready and
  the homelab bot's review requested, then read back; as whoever `gh` is signed in
  as) and `magehand release` (a tag
  and release on an app's repo), both as the owner through `gh`, and
  in a checkout of one of the homelab's repos only, `magehand verify`'s
  temporary worktree of the commit it checks (`git worktree add --detach`
  under the system's temp directory, removed when it is done) and
  `.git/magehand/verified` (the commits that passed), and `magehand hooks install` (and `new`), which writes
  `.git/hooks/pre-push` and never replaces a hook it didn't write; `pr ready
  --force` also comments on the PR that it skipped `verify`; and
  `.magehand/workflow.md` in an app's checkout, with a `/.magehand/` line in
  that clone's `.git/info/exclude` (`magehand rules`, and quietly `status`,
  `check`, `verify`, `new` and the Claude Code session hook: the guide's
  workflow page, never written through a symlink or over a committed file;
  homelab#743), and
  `magehand host move HOST`, only once the production register says
  `moving_to: HOST`, which in the app's clean checkout makes the branch
  `host-move-HOST` from main, rewrites deploy/ for that host (removing the
  other host's deploy/ files, never data), commits, pushes it and opens a
  draft PR as whoever `gh` is signed in as, and
  `magehand init --kind KIND`, which on a repo of the owner's pushes the
  branch `magehand-init` (a commit built from origin's default branch with a
  private index, never from or into the checkout, and never over an existing
  branch of that name) and opens a draft PR as whoever `gh` is signed in as,
  after showing the diff and asking (`--yes` skips the question); it writes
  only `magehand.yaml`, `AGENTS.md`, `CLAUDE.md`, `.claude/settings.json`,
  `.gitignore` and an app's missing `.github/workflows/build.yaml`, merged
  into what the repo has (docs/coding-agent-files.md), and
  `magehand bucket cp` / `sync`, which put objects into that app's own
  bucket only (the app of the checkout you are in; `--app` may only name it), on an explicit command, with the keys of the environment
  asked for (`--env prod` writes production data), and never delete.
  `magehand mcp` installs the MCP SDK into a venv of its own in the cache, from
  the hash-locked `src/magehand/mcp-client-requirements.txt` (PyPI, first use of
  a pin), and calls only the app's dev `/mcp`, as the lab agent.
  `magehand api` sends the one request it is given to the app's dev URL, or
  with `--prod` its production URL, as the owner (a non-GET changes the
  app's data; it says so for production). Under a lab agent's token
  (`MAGEHAND_AGENT_TOKEN`) it sends it as that agent, to dev only:
  `--prod`, `release` and `login` stop before anything is sent.
- Secrets never touch argv (`-e NAME` for docker; the token goes to the
  Keychain on stdin, `security -i`) and never touch disk, except the token's
  0600 file off macOS, where the standard library has no credential store.
  The only secrets magehand prints are the 1-hour app-API access token, on an
  explicit `magehand api token` (like `gh auth token`), and on an explicit
  `magehand db connect --port` that session's own database login, which can
  only read and ends with the command; never the refresh token, the OpenBao
  token or a tunnel's token.
- `check` rules: each is a mistake an app can make about the platform, with a
  guide section to point at (`see`) and a unit test. Errors only for what
  certainly breaks; anything heuristic is a warning. When the platform changes
  a block's keys or options, update `BLOCK_KEYS` (or the catalog's `keys`).
- Tests: `python -m unittest discover -s tests` (no network, no Docker).
  Update README.md's command table with any command change.

## CLI conventions

magehand follows the [Command Line Interface Guidelines](https://clig.dev/),
POSIX exit-status conventions and the
[Heroku CLI style guide](https://devcenter.heroku.com/articles/cli-style-guide).
A new command or option follows the same rules (tests in `CommandLine`):

- Parse with argparse (`build_parser`): every command has `-h/--help` with a
  description and examples; the root help groups commands by task
  (`GROUPS`), one short line each (lowercase, no period, under 80 columns).
- One name per idea across commands: `-a/--app APP` for the app (a lone,
  obvious positional `APP` is fine too), `--json` for machine-readable output
  (a JSON object on stdout) on every command a script or agent reads,
  `--runtime`, `--code`, `--apps-dir`. Prefer flags to positionals.
- Settings: flag > environment variable (`MAGEHAND_*`) > `~/.config/magehand/
  config.json` > default. Never read secrets from flags or env vars of ours.
- Results to stdout, messages and progress to stderr. Exit 0 success, 1
  failure, 2 usage error (`usage(command, message)` or argparse), 130 Ctrl-C.
- Mistakes get a suggestion ("did you mean"), and errors say how to fix
  them. Say what changed when state changes.
- Say what to do next: every command but those in `NO_NEXT` (their output
  is the result itself) ends its human output with `next_line(step)`, the
  one thing to do next or `next: nothing`, and puts it in `--json` as
  `"next"`, on every branch that succeeds (an error says how to fix it
  instead). A step that names a command names its app too: the output may
  be about another app than the checkout's. Tests run the branches.
- The root help lists what a person needs to learn; a command they rarely
  need (`-V` and `-h` cover `version` and `help`) goes in `PLUMBING`, which
  the root help names on one `also:` line.
- Prompt only when stdin is a terminal; otherwise fail and name the flag that
  answers the question (as `setup --dns`).
- Network calls have timeouts; commands are safe to re-run.
- Keep accepting forms that were released (e.g. `runtime use docker`) unless
  a major version removes them.
