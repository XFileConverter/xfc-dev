# xfc-dev

Development workspace tooling for [XFileConverter](https://github.com/XFileConverter).
Every repository is cloned side by side into one folder, and `xfcdev.py` works across all of them.

```
XFileConverter/            ← workspace (not a repo)
├─ xfc-dev/                ← this repo
├─ .github/  xfc-docs/  xfc-registry/  xfc-module-template/
├─ xfc-core/  xfc-manager/  xfc-cli/
└─ xfc-conv-*/  xfc-format-*/ …
```

## Setup

```sh
# tools (Arch: pacman -S github-cli uv; elsewhere see their docs)
gh auth login
uv tool install copier

mkdir XFileConverter && cd XFileConverter
gh repo clone XFileConverter/xfc-dev
./xfc-dev/xfcdev.py clone-all
```

## Commands

| Command | What it does |
|---|---|
| `clone-all [--pull]` | Clones every repository of the org; `--pull` also fast-forwards existing ones |
| `status` | Branch, uncommitted changes, ahead/behind and last tag for every repo |
| `new-module KIND NAME -d "…"` | Renders the module template, `uv lock`, first commit, creates the public GitHub repo, pushes and applies the standard settings |
| `release REPO VERSION` | Sets `project.version`, re-locks, validates the manifest, commits, tags `vVERSION` and (after asking) pushes; CI publishes the release. Refuses versions not above the current one and, without `--allow-major`, a new major version; a failed lock or validation undoes the version change |
| `apply-settings REPO… \| --all` | Standard repo settings: no wiki/projects, delete merged branches, topics `xfc-module` + `xfc-<kind>` for modules, rulesets (protect `main`, admin-only `v*` tags), private vulnerability reporting, immutable releases; Pages for xfc-registry, xfc-docs and xfileconverter.github.io, labels for the registry |
| `update-template REPO… \| --all` | `copier update` in module repos to apply template changes |
| `dev-root [PATH] [--no-sync]` | Writes a dev install root (default `<workspace>/.xfc-root`) whose `state/installed.json` links every local module checkout, and runs `uv sync` in each module repo |
| `run [-e ENTRY] [--] ARGS…` | Runs an entry point (default `entry.cli`) from the dev root through xfc-core's boot, like the launcher will |

Examples:

```sh
./xfc-dev/xfcdev.py new-module core -d "Format model, converter API and planner"
./xfc-dev/xfcdev.py new-module converter pillow -d "Raster images via Pillow"
./xfc-dev/xfcdev.py release xfc-conv-pillow 0.2.0
./xfc-dev/xfcdev.py dev-root
./xfc-dev/xfcdev.py run -- convert photo.png -t webp -O quality=80
```

`run` uses the interpreter `uv python find --system` picks for the entry module (its
`.python-version`), never a venv's: modules' packages come only from their own `.venv`.

Only standard-library Python 3.11+ is needed to run the tool itself (`python3 xfcdev.py …` or `uv run xfcdev.py …`).
