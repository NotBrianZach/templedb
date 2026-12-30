-- Migration 174: releases
--
-- One row per build uploaded to a platform that can point a target at it
-- again (docs/RELEASE_SPEC.md). commit_hash is NOT NULL on purpose: 386 of
-- bza's 393 successful production deployments recorded none, and a build
-- nobody can name cannot be promoted or rolled back to.
--
-- previous_release_id is what the target had before that deployment. It is
-- what a rollback goes to.

CREATE TABLE IF NOT EXISTS releases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    built_for     TEXT NOT NULL,       -- target it was uploaded for
    commit_hash   TEXT NOT NULL,
    platform      TEXT NOT NULL,
    platform_id   TEXT NOT NULL,       -- the platform's own id for the build
    config_hash   TEXT,                -- what the build saw, hashed. NULL: not built by TempleDB
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (project_id, platform, platform_id)
);

ALTER TABLE deployment_history ADD COLUMN release_id INTEGER REFERENCES releases(id) ON DELETE SET NULL;
ALTER TABLE deployment_history ADD COLUMN previous_release_id INTEGER REFERENCES releases(id) ON DELETE SET NULL;
