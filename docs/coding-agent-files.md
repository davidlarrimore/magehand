# Coding agents: the project files each one reads

Where Claude Code, Codex, Antigravity (`agy`) and opencode find a project's instructions, skills, plugins, MCP servers,
permissions and hooks, and what `magehand agents sync` writes for each. It started as the research for step 1 of
homelab#1422 (every agent tool gets its instructions and tools per
project, by the project's kind, instead of machine-wide). Read it before changing what magehand writes for coding
agents. Recheck it when a tool's major version changes: these tools change fast, and this page records what was true
on **2026-12-17**.

| Tool | Version checked | How |
|---|---|---|
| Claude Code | 2.1.348 (the Mac) | Docs (code.claude.com/docs); project-scope plugin install tried in a throwaway `CLAUDE_CONFIG_DIR` |
| Codex CLI | 0.157.1 (the Mac) | Docs (now learn.chatgpt.com/docs) and source at `rust-v0.157.1`; `codex debug prompt-input` in a throwaway `CODEX_HOME` (shows what loads, no model call) |
| Antigravity CLI (`agy`) | 1.5.25 (the Mac) | Docs (antigravity.google/docs) and the docs it ships in `~/.gemini/antigravity-cli/builtin/skills/` |
| opencode | 2.6.1 (not installed) | Docs (opencode.ai/docs) and source (`github.com/anomalyco/opencode`, tag v2.6.1) |

Google replaced Gemini CLI with `agy` for Google AI Pro and Ultra on 2026-06-18, so Gemini CLI is not covered.
"Observed" below means it was tried on this version; everything else is from the tool's docs or source.

## At a glance

| | Claude Code | Codex | agy | opencode |
|---|---|---|---|---|
| **Instructions** | `CLAUDE.md`; `AGENTS.md` only when there is no `CLAUDE.md` | `AGENTS.md` (`AGENTS.override.md` wins) | `AGENTS.md`, `GEMINI.md`, `.agents/rules/*.md` | `AGENTS.md`; `CLAUDE.md` only where there is no `AGENTS.md` |
| **Imports** | `@path` (4 hops) | none | `@[label](path)` | `instructions` globs in `opencode.json` |
| **Project skills** | `.claude/skills/` | `.agents/skills/`, `.codex/skills/` | `.agents/skills/` | `.agents/skills/`, `.claude/skills/`, `.opencode/skills/` |
| **Plugins** | Claude format, per-project enable in `.claude/settings.json` (observed) | **Claude format too**, per-project enable in `.codex/config.toml` (observed) | Own format in `.agents/plugins/<name>/`; imports Claude plugins by converting them | TS/JS modules only |
| **Project MCP** | `.mcp.json` | `.codex/config.toml` `[mcp_servers.*]` | `.agents/mcp_config.json` | `opencode.json` `mcp.servers` |
| **Project permissions** | `.claude/settings.json`, plugin hooks | `.codex/rules/*.rules`, hooks | none (user settings only) | `opencode.json` `permissions` |
| **Hooks** | settings or plugin `hooks/hooks.json` | same shape as Claude's: `.codex/hooks.json` or plugin | `.agents/hooks.json` (own format) | only inside TS plugins |
| **Trust gate** | committed marketplaces, permissions | project config, rules, hooks | MCP, hooks, agents, plugin code | none documented |

The one folder three of them share is **`.agents/skills/`** (Codex, agy, opencode). Claude Code doesn't read it.

## Claude Code

- **Instructions.** Reads `CLAUDE.md` and imports with `@path`. It reads `AGENTS.md` natively (since 2.1.277) only when
  no `CLAUDE.md` exists, so our `CLAUDE.md` = `@AGENTS.md @.magehand/workflow.md` stays right. `.claude/rules/**/*.md`
  also exists, with a `paths:` glob to scope a rule to some files, but only Claude Code reads it.
- **Plugins per project (observed).**
  - `claude plugin marketplace add davidlarrimore/homelab-apps --sparse .claude-plugin plugins --scope project` and
    `claude plugin install homelab-dev@homelab --scope project` write `extraKnownMarketplaces` and `enabledPlugins`
    into the repo's `.claude/settings.json` and nothing into user settings.
  - The plugin is then enabled in that repo and disabled in any other.
  - The plugin itself lives in the user cache (`~/.claude/plugins/cache/`), so the install is **once per machine**: a
    second clone with only the committed file showed it enabled.
  - On a machine with no copy, the committed file alone fetches nothing; Claude Code reports it "isn't installed here".
    magehand has to run the install.
  - **But a project-scope install is keyed by path** (re-tested 2026-12-17 with `claude -p`): a separate clone of the
    same repo reported "enabled in project settings but isn't installed", while `claude plugin list` still showed the
    first clone's install. A **user-scope install turned off at user scope** (`install --scope user`, then `disable
    --scope user`) loads in every clone that turns it on and nowhere else; that is what magehand does.
- **Overrides.** managed > `--settings` > `.claude/settings.local.json` > project > user. A user's `false` can't turn off
  a project's `true`; `settings.local.json` can.
- **Updates.** Auto-update runs after the first message of a session, for marketplaces with `autoUpdate: true` (set it
  in the committed entry). `DISABLE_AUTOUPDATER`, which the desktop app sets, turns plugin updates off too;
  `FORCE_AUTOUPDATE_PLUGINS=1` turns them back on (not tried in the desktop app). Until that is proven, magehand's
  session-hook refresh stays.
- **Contents.** A plugin can carry skills, agents, commands, hooks, `.mcp.json`, output styles and monitors. A
  `CLAUDE.md` at the plugin's root is **not** loaded: instructions go in skills. Plugin skills are namespaced
  (`homelab-dev:dev-backend`), so a repo's own `.claude/skills/` never clashes with them.
- **Cloud sessions** (claude.ai/code) read the repo's `.claude/settings.json` but don't add a marketplace it declares.
  They get the plugin only through claude.ai's own plugin settings or an org marketplace.

## Codex

- **Instructions.** `AGENTS.md` (or `AGENTS.override.md`, which replaces it) in each folder from the git root down to the
  working folder, closest last, 32 KiB in all. `project_doc_fallback_filenames` adds other names, in a trusted project
  only. No imports: `@.magehand/workflow.md` means nothing to Codex.
- **Skills.**
  - `.agents/skills/` in each folder from the git root down, and `.codex/skills/` at the root. Both load with or without
    trust (observed).
  - `~/.codex/skills`, where magehand copies today, is marked **deprecated** in the source. `~/.agents/skills` is the user
    path.
  - Two skills with one name both load, unmerged.
- **Plugins: Claude Code's format works (observed).**
  - Codex reads `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`, so homelab-apps' marketplace serves
    both tools.
  - `codex plugin marketplace add owner/repo --sparse PATH` and `codex plugin add homelab-dev@homelab` install into
    `$CODEX_HOME/plugins/cache/`. Plugin skills are namespaced the same way.
  - A trusted project's `.codex/config.toml` with `[plugins."homelab-dev@homelab"] enabled = true` turns a
    user-disabled plugin on in that repo only (observed).
  - The project file can't install: the plugin must be in the user cache.
  - Git marketplaces don't update by themselves; `codex plugin marketplace upgrade` does.
- **Project config.** `.codex/config.toml` (MCP servers, plugins, rules, hooks) loads only when the user config trusts
  the path (`[projects."/path"] trust_level = "trusted"`, the first-run prompt). `AGENTS.md` and skills need no trust.
- **Rules and hooks.**
  - `.codex/rules/*.rules` (`prefix_rule`, as magehand writes today) per project when trusted.
  - Hooks use Claude Code's shape and event names, in `.codex/hooks.json` or a plugin, and plugin hooks get
    `CLAUDE_PLUGIN_ROOT`.
  - Each hook needs a one-time review (`/hooks`).
- **Subagents** are TOML (`.codex/agents/*.toml`), not Claude's markdown.

## Antigravity CLI (`agy`)

- **Instructions.**
  - `AGENTS.md`, `GEMINI.md`, `.agents/AGENTS.md` and `.agents/rules/*.md`, in each folder from the working folder up to
    the git root.
  - `AGENTS.md` needs no frontmatter. A rule in `rules/` needs `trigger:` (`always_on`, `glob`, `model_decision`) or it
    is **dropped silently**.
  - Imports: `@[label](path)`.
  - 24 KB per file; 20k tokens for always-on rules together.
  - It doesn't read `CLAUDE.md`.
- **Skills.**
  - `.agents/skills/<name>/SKILL.md` (`description` required), one level deep. `.agents/skills.json` can add paths.
  - User paths: `~/.gemini/config/skills/` and `~/.agents/skills/`.
  - Every skill is also a `/name` command.
- **Plugins.**
  - A workspace plugin in `.agents/plugins/<name>/` (`plugin.json`, `skills/`, `agents/`, `rules/AGENTS.md`,
    `mcp_config.json`, `hooks.json`) is active only in that project.
  - `agy plugin install` takes a GitHub URL or a Claude-format folder and **converts** it into
    `~/.gemini/config/plugins/`. Its on/off state is global (`~/.gemini/config/config.json`).
  - There is no `update` command.
  - One quirk: `agy plugin uninstall --help` treats `--help` as a plugin name.
- **MCP.** `.agents/mcp_config.json`: `{"mcpServers": {name: {"serverUrl": …, "oauth": {"clientId": …}}}}`, Streamable
  HTTP only. OAuth uses the server's protected-resource metadata and PKCE, with the redirect
  **`https://antigravity.google/oauth-callback`** (sign in from `/mcp`, then paste the code). An authentik MCP client
  must allow that redirect URI, unlike Claude Code's localhost callback.
- **Permissions.** Only in user settings (`~/.gemini/antigravity-cli/settings.json` `permissions.allow|ask|deny`) or
  `--settings` per session. **There is no project-level permissions file**, so the pre-approved commands can't be
  given per project.
- **Hooks.** `.agents/hooks.json` (SessionStart, Pre/PostToolUse, Stop, …), with its own decision format.
- **Subagents.** `.agents/agents/*.md` with Antigravity's tool names (`run_command`, `edit_file`, …).
- **Trust.** Restricted mode blocks a repo's MCP config, hooks, agents and plugin code. Rules and skills always load.

## opencode

- **Instructions.** `AGENTS.md` in each folder up to the project root; `CLAUDE.md` only in a folder without an
  `AGENTS.md`, so in our repos it reads `AGENTS.md` and never sees `CLAUDE.md`'s workflow import. `instructions` in
  `opencode.json` adds files by glob, which is how it can read `.magehand/workflow.md`.
- **Skills.** `.agents/skills/`, `.claude/skills/` and `.opencode/skills/` in every folder up to the filesystem root. It
  also reads **`~/.claude/skills`, `~/.agents/skills` and `~/.claude/CLAUDE.md` on every run**: whatever magehand puts
  there machine-wide reaches opencode in every repo.
- **Agents and commands.** `.opencode/agents/*.md` and `.opencode/commands/*.md`; it does not read `.claude/agents/`.
- **Plugins.** TS/JS modules (`.opencode/plugins/`, npm or git). No Claude plugins, no marketplaces.
- **MCP.** `opencode.json` `mcp.servers.<name>` (`type: "remote"`, `url`, `oauth`); remote OAuth on by default.
- **Permissions.** `opencode.json` `permissions`: ordered `{action, resource, effect}` rules, where the last match wins.
  They work per project.
- **Config.** `opencode.json(c)` in the repo or `.opencode/`. The user folder is `~/.config/opencode/`.
  `OPENCODE_CONFIG_DIR` *replaces* it in v2.

## What magehand does with it

`magehand agents sync` (homelab#1422 steps 4 and 5) sets up one checkout by its kind (`magehand.yaml`). Nothing is
installed machine-wide on a laptop: a session in any other repo gets none of it.

- **Codex, Antigravity, opencode:** the kind's skills, copied into `.agents/skills/` (the one folder all three read),
  generated and kept out of Git by a block in the clone's `.git/info/exclude`. Codex takes them from there only: magehand
  no longer copies skills into `~/.codex/skills` on a laptop, so they load in this repo and once. Impeccable's `.agents/skills` copy is the one its release writes for Codex (`$impeccable`, its
  Codex agent files); Antigravity and opencode use it as a plain skill. Its hooks are not installed (homelab#832).
- **Claude Code:** the kind's plugin, installed once per machine at user scope and turned off there, and updated,
  where the repo's committed `.claude/settings.json` enables it (which turns it on there); `magehand check` warns when an app's doesn't. An app's design skills are
  copied into `.claude/skills/` (Impeccable's Claude flavour) and Impeccable's sub-agents into `.claude/agents/impeccable/`,
  out of Git as above. An older setup's user-scope `homelab-dev` is turned **off** at user scope, not uninstalled: a
  project's `true` beats the user's `false`, and an uninstall would also take the cached copy the enabling repos
  load. Impeccable's own hooks in `~/.claude/settings.json` (if its installer added them) point at the removed
  `~/.claude/skills/impeccable` and skip themselves.
- **A skill the repo pins itself** (`skills-lock.json`, the `skills` CLI's) is left to it, in every folder.
- **Instructions:** every tool reads `AGENTS.md`, which tells agents to read `.magehand/workflow.md` (an app's; Claude
  Code imports it through `CLAUDE.md`).
- **A repo's kind** is `magehand.yaml`'s `kind:` — `app`, `designer`, or `basic` (neither yet, such as a game:
  no platform plugin and no platform rules, so `agents sync` writes nothing; its own `AGENTS.md` and skills are
  all its agents get). A new repo gets it from its template or `magehand new`; an existing one from `magehand init
  --kind KIND`, in a draft PR (homelab#1422 step 7). `init` writes the committed files a template has, merged
  into what the repo has, never over its own rules:
  - `magehand.yaml`;
  - `AGENTS.md` (an app or a Designer project): the template's platform part on top, the repo's own rules below
    `## This app` / `## This repo`, their headings one level down; a basic project's is untouched;
  - `CLAUDE.md`: `@AGENTS.md` (when there is an `AGENTS.md`) and an app's `@.magehand/workflow.md` added at the top;
  - `.claude/settings.json`: the kind's plugin and marketplace merged in, the rest kept (not for a basic project);
  - `.gitignore`: the template's missing entries, never one that would ignore a tracked file;
  - an app's `.github/workflows/build.yaml`, if missing.

  A file that is a symbolic link or isn't UTF-8 is left as it is and reported, and so is the repo's own skill
  named like one the kind brings. The generated copies come later, from `agents sync`, as above.
- **Not yet:** per-tool MCP files (`.agents/mcp_config.json`, `.codex/config.toml`, `opencode.json`) and per-project
  pre-approved commands; magehand's approvals stay machine-wide for Claude Code and Codex.

## What the research meant for homelab#1422

1. **One package for Claude Code and Codex.** homelab-apps' Claude-format marketplace and plugins work in both, enabled
   per project by a committed file (`.claude/settings.json`; `.codex/config.toml`, which needs trust). magehand installs
   the plugin **once per machine**, disabled for Codex and not enabled for Claude Code at user scope, then turns it on
   per project.
2. **Antigravity and opencode share `.agents/skills/`.** Generated per checkout and gitignored, as
   `.magehand/workflow.md` is. Codex reads that folder too, so Codex takes its skills from **either** the plugin or
   `.agents/skills/`, not both: they would load twice.
3. **`AGENTS.md` is the one instruction file everyone reads.** Claude Code reaches it through `CLAUDE.md`'s import. The
   workflow page needs a way in for each tool:
   - Claude Code: the `CLAUDE.md` import;
   - agy: an `@[…]` import;
   - opencode: `instructions`;
   - Codex: no import exists. The options are a generated per-checkout `AGENTS.override.md`, a skill, or the
     sentence in `AGENTS.md` that tells agents to read it.
4. **MCP is one file per tool**, each with the server's URL and client id, all committed: `.mcp.json`,
   `.codex/config.toml`, `.agents/mcp_config.json`, `opencode.json`. Each authentik MCP client must allow the redirect
   of every tool used with it, including agy's `antigravity.google` callback.
5. **Pre-approved commands per project:**
   - Claude Code and Codex: hooks in the plugin (one shape for both);
   - opencode: `permissions` in `opencode.json`;
   - agy: **none per project**; it keeps the prompts or needs a user-level entry.
6. **Updates.**
   - Claude Code updates the plugin itself, except under the desktop app's `DISABLE_AUTOUPDATER`.
   - Codex needs `codex plugin marketplace upgrade`.
   - Generated folders are rewritten by magehand's sync.
   - The session-hook refresh stays until the desktop app's plugin updates are proven.
7. **Machine-wide installs leak further than thought.** opencode reads `~/.claude/skills` and `~/.claude/CLAUDE.md`
   everywhere, and Codex's `~/.codex/skills` is deprecated. Both are reasons to finish the move off machine-wide
   installs.
8. **Cloud Claude Code sessions** don't get a plugin from the repo's settings. They need it set up on claude.ai:
   separate work, not in homelab#1422 yet.
