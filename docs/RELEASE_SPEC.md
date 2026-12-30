# Releases: staging, promote, rollback

**Status:** Agreed 2026-12-29. Phases 0 and 1 built, 2 and 3 not started
**Date:** 2026-12-29
**Scope:** apps deployed by `templedb deploy project` (today `bza` and
`woofs_projects`). NixOS machines are out of scope: they have generations.

## Summary

Add one object, the **release**: a build that has been uploaded, has an id on
its platform, and can be pointed at. Staging, promoting and rolling back are
then the same act, which is pointing a target at a release.

```bash
templedb deploy project bza --target staging   # build, upload, check. Production is untouched
templedb deploy promote bza                    # production gets the release staging has
templedb deploy rollback bza                   # production gets the release it had before
templedb deploy releases bza                   # what exists, and which target has which
```

Most of the surface already exists. The commands are there and, for these two
apps, they do not work. This spec mostly makes them true.

---

## 1. What existed before

Checked on 2026-12-29, before Phase 0, against the code and the live database.

| Piece | State for bza and woofs |
|---|---|
| `deploy project --target X` | **The target does not choose where the code goes.** It selects scoped variables and labels the history row. `deploy_cmd`, `worker_name` and `static_env` are one set per project. |
| `deploy rollback` | Refuses any project that has an `app_deploy` config, which is both of them. It asks "Proceed?" before it refuses. 0 rows in `deployment_rollbacks`. |
| `deploy bg` (blue-green) | Cannot work. `record_deploy()` has no caller, so the state row `swap()` updates never exists. It runs `wrangler routes update`, which wrangler rejects. `bg status bza` still reports `BLUE <-- LIVE` on `aireadalong-blue`, a Worker that does not exist. |
| `deploy targets` | Works, and holds a URL per target. Nothing in `deploy project` reads it. |
| `deploy trigger` | `bza@main -> production` is ON. No trigger of any project has ever fired: `match_triggers` does not select `branch_pattern`, so it raises `KeyError` on every commit, and that was logged at debug level only. |
| `deploy health-check`, `deploy schedule` | Work. They compare the commit the site reports at `/api/version` with the one expected. Reuse as they are. |
| `deploy history` | Works, but does not record the platform's id for what was uploaded, so nothing can be pointed at again. |
| `deploy migration` | `status` works. It recommends `deploy migration apply`, which is not a command. |

### What this has already cost

- `deploy project bza --target staging` releases to **production**. So did bza's
  own `scripts/deploy.sh dev`.
- `deploy project woofs_projects --target production` would build for one target
  and upload to the `woofs-staging` site. A person found this and blocked it with
  a refusal written into `pre_deploy_test`. That guard belongs here.
- bza now carries its own `scripts/staging.mjs` (221 lines) to get staging,
  promote and rollback. The next app would have to write it again.

---

## 2. The model

- **Release.** One uploaded build: project, commit, platform id, and the target
  it was built for. It never changes after upload.
- **Target.** A named address (`staging`, `production`) that has one release at a
  time. The existing `deployment_targets` rows.
- **Deployment.** The event of a target getting a release. The existing
  `deployment_history` rows, plus a link to the release.

Three rules follow.

1. **A command that cannot tell where it is going stops.** A target with no
   configuration is an error, never a fallback to production.
2. **What is live is asked of the platform, not remembered.** Our tables say what
   we did. `bg status` shows what happens when they are used to say what is true.
3. **A promote says whether it ships the same bytes.** See section 4.

---

## 3. Configuration

`app_deploy` gains `targets`. Anything a target does not set comes from the
project level, so a config without `targets` keeps working for `production` only. A target with
no `activate` has no releases and is deployed with `deploy_cmd`, as before.

```json
{
  "platform": "cloudflare-workers",
  "build_cmd": "npm run build:cf",
  "worker_name": "aireadalong",
  "check_paths": ["/", "/learn", "/knowledge"],
  "targets": {
    "staging":    { "activate": "preview", "alias": "staging", "data": "production" },
    "production": { "activate": "live", "promote_from": "staging" }
  }
}
```

| Key | Meaning |
|---|---|
| `activate` | `preview`: upload at its own address, no real traffic. `live`: takes the traffic. |
| `promote_from` | The target whose release this one accepts. |
| `data` | Which target's database this one uses. If it is not its own, `deploy project` and `promote` say so. |
| `static_env`, `deploy_cmd`, `worker_name` | As now, but may be set per target. |
| `alias` | Name of the preview address. The target's own name if not set. |
| `check_paths` | Pages that must answer 200 after a target changes. |

URLs stay in `deployment_targets.access_url`. A target must exist in both places,
and a release to one with no address is refused.

A preview is built with the variables of the target that promotes from it, since
that is where the same build ends up. `BUILD_SHA` is set to the commit.

---

## 4. Platforms

Each platform implements these operations. The commands call these and know
nothing about Cloudflare.

```python
class ReleaseBackend:
    promotes = 'same-build'            # or 'rebuild'
    def upload(self, build, target) -> str: ...      # returns the platform id
    def activate(self, platform_id, target): ...
    def current(self, target) -> str: ...            # asked live
    def exists(self, platform_id) -> bool: ...       # can it still be pointed at?
    def commit_of(self, platform_id): ...            # for builds something else uploaded
```

| Platform | Upload | Activate | Promote |
|---|---|---|---|
| `cloudflare-workers` | `wrangler versions upload --preview-alias A --tag COMMIT --secrets-file F` | `wrangler versions deploy ID@100` | same build |
| `cloudflare-pages` | `wrangler pages deploy DIST --project-name P` | the upload is live at once | rebuild |
| `custom` | `deploy_cmd` | none | rebuild |

**Same build** means production gets the bytes that were tried on staging. It
takes seconds. It needs one build that works at both addresses, so the app must
decide what it is from the address and not from a build variable.

**Rebuild** means the same commit is built again with the other target's
settings. This is right for woofs, whose staging has a different database built
into the page. It is a weaker promise, and the command prints it:
`Rebuilding 7BF1B54C for production. This is the tested commit, not the tested build.`

**Secrets travel with the upload.** Today every deploy runs `wrangler secret put`
once per secret. Each of those creates a new version and puts it live at once, so
one deploy leaves dozens of versions, and the newest is never the one that was
uploaded. `--secrets-file` makes it one version. The file is written with mode
0600 in a fresh directory and removed in a `finally`.

---

## 5. Commands

### `deploy project <slug> --target T`

1. Refuse if `T` is not configured.
2. Build in a directory of its own per target. Hold the existing lock.
3. Upload. Record the release.
4. If `activate` is `live`, activate it.
5. Wait until the address reports this commit three times in a row, then load
   every `check_paths` page.
6. On failure, say whether production changed. For `preview` it did not.

### `deploy promote <slug> [--to production]`

The source is the target's `promote_from`. It refuses when:

- staging's release is **older** than what the target has, by commit order.
  `--force` overrides;
- the platform splits the target's traffic between two versions;
- the release is no longer on the platform.

It warns, and continues, when there are commits newer than the release, or when
`deploy migration status` lists something pending. A warning and not a refusal,
because bza's `supabase/setup` scripts are not tracked there and the list is not
complete.

### `deploy rollback <slug> [--to-release ID]`

For an app with a release backend, activate the release the target had before.
No build, and every check comes before the "Proceed?" question. A second rollback
goes further back, not forward again. After a promote that failed before anything
changed it refuses, since going back would then skip what is live.

Rollback moves code only. It prints that the database has not gone back, and that
the secrets are the ones that build was uploaded with.

### `deploy releases <slug>`

```
RELEASE  COMMIT    BUILT             ON
r41      5B4E5B95  2026-12-29 19:06  production
r42      9C01D2AA  2026-12-30 10:12  staging   (3 commits ahead of production)
```

The `ON` column comes from `current()`. If the platform disagrees with our last
row, the line says so.

---

## 6. Schema

```sql
CREATE TABLE releases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    built_for     TEXT NOT NULL,
    commit_hash   TEXT NOT NULL,
    platform      TEXT NOT NULL,
    platform_id   TEXT NOT NULL,
    config_hash   TEXT,               -- names and values the build saw, hashed. NULL: not built here
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (project_id, platform, platform_id)
);
ALTER TABLE deployment_history ADD COLUMN release_id INTEGER REFERENCES releases(id);
ALTER TABLE deployment_history ADD COLUMN previous_release_id INTEGER REFERENCES releases(id);
```

`commit_hash` is `NOT NULL` on purpose. 386 of bza's 393 successful production
rows have none, and those can never be rolled back to.

`deployment_history.deployment_type` gains `promote` and `rollback`. A dry run
gets the status `dry_run`. It used to be recorded as `success`.

`previous_release_id` is what the target had, and what a rollback goes to. When
that build was put there by something else, a row is added for it.

---

## 7. Telling open tabs about a new version

This part belongs to the app. TempleDB owns only the contract it already checks:

`GET /api/version` returns `{"sha": "<commit>", "builtAt": "<time>"}`, uncached.

An app that serves it gets health checks, release checks and an update prompt
from one endpoint. bza's `lib/appUpdate.ts` and `UpdatePrompt.tsx` are the
reference. Three things there are worth copying: ask for two matching answers
before believing a new version, never reload a working page by itself, and reload
once when a page's own files are gone.

---

## 8. Order of work

Each phase is useful alone.

**Phase 0: stop the wrong thing from happening.** No schema change.
- `deploy project --target T` refuses a `T` that has no configuration.
- `deploy rollback` checks before it asks.
- Remove `deploy bg` and its table, and bza's `blue_green` config.
- Log a failed deploy trigger as an error. Switch the `bza@main` trigger off.
- Remove the `deploy migration apply` hint.

Trigger matching itself is still broken, on purpose. Repairing it would start
`woofs_projects@main -> staging` and `release/* -> production` on every matching
commit, through `deploy run`, which also applies database migrations. Both were
switched off on 2026-12-29, so nothing depends on it until Phase 3.

*Done when* `--target staging` on today's bza config exits non-zero, runs no
command, and writes no history row.

**Phase 1: releases on Cloudflare Workers.** Table, backend, per-target config,
`deploy project`, `releases`, `promote`, `rollback`.

*Done when* bza is staged, promoted and rolled back with these commands, the
version id on production equals the one that was on staging, and
`scripts/staging.mjs` is deleted. Met on 2026-12-29 (deployments 628 to 631).
A direct deploy to a live target has only been run against the fake platform.

**Phase 2: Pages and `custom`.** Rebuild promotes.

*Done when* woofs' production has its own site and its handwritten refusal is gone.

**Phase 3: the rest of the graph.** Releases in `provenance deployment` and the
GUI. A trigger may stage on commit. It may not promote.

### Tests

A fake backend that records calls covers every refusal in section 5, and:

- an unknown target makes no call at all;
- promote passes `activate` the exact id `upload` returned;
- a rollback after a failed promote goes to the release that was live;
- a target whose platform disagrees with our table is reported, not trusted;
- the secrets file is gone after a failed upload.

One manual run against a throwaway Worker before Phase 1 is called done. Unit
tests would not have caught `wrangler routes update`.

---

## 9. Decisions

Made 2026-12-29.

1. **Production accepts a direct deploy**, with a printed note that staging was
   skipped. An urgent fix should not need two steps.
2. **`bza@main` triggers nothing until Phase 3**, then staging.
3. **Blue-green is removed.** Workers versions give the same instant switch
   without a second Worker and a second set of secrets.

4. **The two `woofs_projects` triggers are off** until woofs has its own production
   site (Phase 2).

## Not known yet

- How long Cloudflare keeps an old version available to activate. `exists()`
  covers it, but the limit decides how far back a rollback can reach.
- Whether a Workers preview address can be put on the app's own domain. Google
  sign-in and shared cookies would be simpler if so.
