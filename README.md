![TempleDB](assets/banner.svg)

# TempleDB

**Trace a running system back to the decisions that shaped it. Follow a proposed change forward to the code and checks it could affect.**

TempleDB is a local development tool that connects source files, commits, Nix builds, deployments, agent sessions, design reports, and test evidence in SQLite. You can query those connections from the CLI, explore them in a browser, or pick up an agent's work in Emacs.

Say you're changing a shared Python module. You want to know who calls it, why the current implementation exists, and whether yesterday's checks still tell you anything. TempleDB lets you ask all three questions against the same project history.

[Try it](#try-it) · [Investigate a change](#investigate-a-change) · [Work with agents](#work-with-agents) · [How the graph works](#how-the-graph-works) · [Development](#development)

## Try it

With [Nix](https://nixos.org/download/) and flakes enabled, build the CLI and put it on your path for this shell.

```bash
nix build github:NotBrianZach/templedb#templedb
export PATH="$PWD/result/bin:$PATH"
templedb --help
```

### Find the caller in a two-file project

Run this Bash example in one block. The subshell gives TempleDB a temporary database and leaves your usual database setting alone. The example prints the directory so you can inspect it afterward.

```bash
(
  set -eu
  demo=$(mktemp -d)
  echo "Demo directory: $demo"
  export TEMPLEDB_PATH="$demo/templedb.sqlite"
  mkdir "$demo/shop"

  cat > "$demo/shop/pricing.py" <<'PY'
def total(subtotal, tax):
    return subtotal + tax
PY

  cat > "$demo/shop/receipt.py" <<'PY'
from pricing import total

def receipt():
    return total(5000, 400)
PY

  templedb admin db migrate
  templedb project import "$demo/shop" --slug shop --allow-non-nix
  templedb graph build-deps shop
  templedb graph importers shop pricing.py
)
```

Look for **`receipt.py`** in the last command's output. TempleDB resolved the import by reading the stored source. It didn't need to run the shop application. This is a file-level dependency. Establishing which function is called takes a separate analysis.

### Use your own project

First check which executable and database you're using. On an existing installation, back up the database before applying pending migrations.

```bash
templedb admin which
templedb admin db migrate
templedb project import "$HOME/src/myapp" --slug myapp
templedb project list
```

Replace the path and slug with your own. Import stores project content and can create a `.templedb` marker in the source directory. Add `--allow-non-nix` if the project has no `flake.nix`. Choose a new slug unless you intend to update an existing project.

The next commands populate the entity graph from records already in the database. Both operate across projects. The Python adapter parses stored Python files and links definitions and calls it can resolve.

```bash
templedb ingest git
templedb ingest python
templedb gui
```

## Investigate a change

These examples assume TempleDB itself is indexed under the slug `templedb`. A new import can answer source questions. Deployment, session, and evidence queries need corresponding records.

### What could break?

```bash
templedb impact templedb src/logger.py --layer code --paths
templedb impact templedb --symbol assert_claim
```

Start with the paths. A direct import and a longer chain of possible callers give you different reasons to inspect a file. [Impact analysis](docs/IMPACT_ANALYSIS.md) reports gaps in what the graph can see. An empty result alone can't establish that a change is safe.

### Which checks need to run?

```bash
templedb verify --affected src/logger.py --plan --explain
```

This previews the plan without running checks. Remove `--plan` to execute it. For a full pass over the database invariants, use `templedb doctor entities`.

**An impact path can add work. Only matching input digests can justify reusing a check.** That distinction matters when the graph misses a dependency. [Incremental verification](docs/INCREMENTAL_VERIFICATION.md) covers TempleDB's doctor checks. Keep running your application's test suite.

### What did we establish?

```bash
templedb claims status templedb
templedb claims stale templedb
```

Pick an ID from the results and run `templedb claims explain <id>` to inspect the supporting evidence and objections. A passing test run is a historical observation. Whether it applies to the code in front of you depends on what actually ran and which inputs have changed.

Read about [execution identity](docs/EXECUTION_IDENTITY.md), [claims and warrants](docs/CLAIMS_AND_WARRANTS.md), and [how TempleDB evaluates support](docs/CLAIMS_CALCULUS.md). The last of these evaluates the structure of an argument. It cannot establish that every underlying assumption is true.

### Why is this running?

Start from whichever identifier you have. Substitute a recorded machine name, deployment ID, or report path.

| Question | Command |
| --- | --- |
| What has this machine run? | `templedb provenance machine <name>` |
| Which target and commit belong to this deployment? | `templedb provenance deployment <id>` |
| Which commits implement this decision? | `templedb provenance report <path>` |
| What connects two entities? | `templedb entity paths <kind/ref> <kind/ref>` |

## Work with agents

The [Emacs integration](integrations/emacs/templedb-agent.el) provides a project manager, a roster of sessions, and individual conversations. Use `M-x templedb-agent-manager` for the project view or `M-x templedb-agent-roster` to open a session, dispatch work, or answer a pending question.

```bash
templedb ai agent sessions --project templedb
templedb context entity File/templedb/src/logger.py
```

Use `templedb context session <id>` to reconstruct what matters for an earlier session. [Agent context](docs/AGENT_CONTEXT.md) ranks relevant records, cites their sources, and reports gaps. Check those gaps before relying on the summary.

For a configured Claude Code installation, check the provider before starting a headless run. The second command sends a prompt to Claude Code and may incur usage charges.

```bash
templedb ai agent doctor --provider claude-code
templedb ai agent run --project templedb --provider claude-code \
  --policy readonly -m "Trace the callers of assert_claim and cite the source files."
```

The [run policy](src/agent/guard.py) filters tool calls. It is **not a sandbox**. Use limited credentials and isolate workspaces when running unattended agents.

| Interface | Entry point |
| --- | --- |
| Local web UI | `templedb gui` |
| Emacs agent backend | `templedb ai agent serve --stdio` |
| MCP server for other clients | `templedb ai mcp serve` |

## How the graph works

Git records committed source. Nix identifies build inputs and store paths. An agent session records a conversation. TempleDB keeps the links between them, including which authority supplied a fact and when it was observed.

For example, a report can motivate a commit, a deployment can reference that commit, and a machine can be the deployment target. You can follow those links in either direction when the records exist.

There are two distinct operations behind a query.

1. **Observe** an external system and store what it reported.
2. **Project** those records into typed entities and relations.

For example, `templedb ingest git` reads TempleDB's file and commit tables. It doesn't fetch a remote or rescan your working tree. Rebuilding the graph from yesterday's observations still gives you yesterday's view.

See [the entity graph design](docs/ENTITY_GRAPH_DESIGN.md) for the model and [the adapter inventory](docs/INGEST_ADAPTERS.md) for what each adapter reads.

## Development

```bash
git clone https://github.com/NotBrianZach/templedb.git
cd templedb
nix develop
python3 -m pytest tests/ -v
```

Read [the development guide](CLAUDE.md) before editing shared workspaces. It covers session ownership, concurrent edits, local commits, and publishing. For a design change, start with `templedb reports new "Your title"` and reference the report in the implementing commit.

- [Nix package and Home Manager options](flake.nix)
- [CLI command registration](src/cli/__init__.py)
- [Earlier operations reference](https://github.com/NotBrianZach/templedb/blob/64d31fc74da2ab96e3a797f29b85a755765fbc3d/README.md#the-daily-workflow) for editing, deployment, key management, NixOS configuration, backup, and sync. This is a historical snapshot. Check the installed command's `--help` before using it.

---

> “God's temple is everything.” — Terry A. Davis
