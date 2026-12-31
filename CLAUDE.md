# Agent Instructions

Read this entire file before starting any task.

## Tech Stack
- **Backend API:** Python with aiohttp
- **Slicing engine:** PrusaSlicer
- **Deployment:** Docker
- **CI/CD:** GitHub Actions
- **Infrastructure:** AWS

## Scope & Planning
- **Plan first:** Outline a brief plan before modifying files on multi-step tasks.
- **Small diffs:** Change one file, function, or logical slice at a time.
- **Surgical Changes:** Don't "improve" adjacent code, don't refactor what isn't broken, and every changed line has to trace back to the request.
- **Strict scope:** Touch only files directly required. No unrequested refactors or formatting sweeps.
- **Flag, don't fix:** Note unrelated bugs or improvements in your response or a `TODO`—never alter unrelated code.
- **Pull Requests:** When making any changes, a pull request must be created to be approved.

## Code Quality
- **Match existing patterns:** Follow current conventions, naming, and structure.
- **Keep it simple:** Write the simplest working solution. No premature abstractions or speculative wrappers.
- **Reuse first:** Check for existing helpers and components before creating new ones.
- **No clutter:** Leave zero dead code, unused imports, commented-out blocks, or obvious comments.

## Never-Touch Boundaries
Never commit secrets, passwords, and API keys.

Do not modify without explicit approval:
- `.env*` files and secrets
- CI/CD, deployment, and infra configs
- Database migrations and core schemas
- Lockfiles (unless explicitly updating dependencies)

## Verification
- **Verify changes:** Run linters, type-checks, and tests after editing.
- **Two-strike limit:** If a fix or test fails twice, stop patching, explain the root cause, and ask for input.
- **Summarize concisely:** Briefly explain changes, trade-offs, and edge cases.

## Self-Correcting Rules Engine

This file contains a growing ruleset that improves over time. **At session start, read the entire "Learned Rules" section before doing anything.**

*** How it works

1. When the user corrects you or you make a mistake, *immediately append a new rule** to the "Learned Rules" section at the bottom of this file.
2. Rules are numbered sequentially and written as clear, imperative instructions.
3. Format: N. CATEGORY Never/Always do X - because Y.
4. Categories: "[CODE]", "[ARCH]", "[TOOL]", "[PROCESS]", "[DATA]", "[UX]", "[OTHER]"
5. Before starting any task, scan all rules below for relevant constraints.
6. If two rules conflict, the higher-numbered (newer) rule wins.
7. Never delete rules. If a rule becomes obsolete, append a new rule that supersedes it.

### When to add a rule

- User explicitly corrects your output ("no. do it this way")
- User rejects a file, approach, or patten
- You hit a bug caused by a wrong assumption about this codebase
- User states a preference ("always use X", "never do Y")

### Rule format example

...
14. [CODE] Always use 'bun' instead of 'npm' - user preference, bun is installed globally.
15. [STYLE] Never add emojis to commit messages - project convention.
16. [ARCH] API routes live in src/server/routes/, not src/api/ - existing codebase pattern.
...

---

## Learned Rules
<!-- New rules are appended below this line. Do not edit above this section. -->

1. [CODE] Always use the vendor bundle's file name (`PrusaResearch`), not its `repo_id` (`prusa-fff`), in `config/PrusaSlicer.ini` vendor sections - because PrusaSlicer otherwise silently slices with default printer and filament presets.
2. [PROCESS] Always add new dependency ecosystems to `.github/dependabot.yml` - because dependency versions should be checked automatically.
3. [PROCESS] Always open a separate pull request for each unrelated change, on its own branch from `main` - because the user wants to review and merge changes independently.
4. [CODE] Always keep test models in `tests/fixtures/`, never inline in test code - because the user wants test data separate from test logic.
5. [CODE] Avoid dense inline Python such as multi-part comprehensions, nested expressions, and long chained calls; use plain loops and named steps instead - because the user finds them easier to read.
6. [CODE] Always drop unprintable 3MF items before centering - because PrusaSlicer includes them in the layout it centers and pushes the real parts off the bed.
7. [CODE] Always set `app.WORK_DIR` in the setup of each test class - because other test classes point it at a temporary directory that is already deleted.
