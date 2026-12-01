-- Register the OpenRouter provider: non-Claude models for Temple Agent.
--
-- Until now `agent_providers` held exactly two rows -- `fake` (a stub for
-- tests) and `claude-code` -- so "which model is this session on?" had
-- one real answer. OpenRouter is a single API key in front of ~470
-- models from OpenAI, Google, DeepSeek, Meta, Mistral, xAI and others,
-- which makes it the cheapest way to get all of them at once instead of
-- a provider class per vendor.
--
-- ── Why this is a plain row and not a schema change ──────────────────
--
-- `agent_providers` already has every column this needs: `provider_kind`
-- selects the class in `service._get_provider`, and `config_json` carries
-- the per-provider settings. The one thing that was missing was not
-- schema but plumbing -- `config_json` had never been *read*. Every call
-- site instantiated providers with `config=None`, which was invisible
-- because `ClaudeCodeProvider`'s only config key (`executable`) has a
-- correct fallback. `service._provider_config` now decodes it, so this
-- row's settings actually arrive.
--
-- ── Why `default_model` is pinned here rather than left to the code ──
--
-- A model id is a moving target: OpenRouter retires ids, and a retired
-- default turns into an HTTP 404 on the first message of a new session --
-- i.e. a failed run, which reads as a broken integration rather than as
-- a stale constant. Keeping it in the DB means re-pointing it is an
-- UPDATE, not an edit-plus-rebuild of the nix package. `openai/gpt-4o-mini`
-- was verified present in the live catalogue on 2026-12-01.
--
-- `max_tokens` is deliberately generous but finite. Without a cap, a
-- model that loops costs real credit against a $50/week key; with one,
-- the worst case is a truncated reply.
--
-- ── What this provider cannot do ─────────────────────────────────────
--
-- No tools. The run policies in `agent/guard.py` are enforced by a Claude
-- Code PreToolUse hook, and nothing in a raw chat-completions call goes
-- through it, so a tool loop here would be a second unguarded path to
-- Bash and Edit. Sessions on this provider converse; they do not act.
-- See the docstring in src/agent/providers/openrouter.py.

INSERT OR IGNORE INTO agent_providers (name, provider_kind, executable, enabled, config_json)
VALUES (
    'openrouter',
    'openrouter',
    NULL,
    1,
    json('{"default_model": "openai/gpt-4o-mini", "max_tokens": 8192}')
);

-- A named row per model is NOT the design: `provider_kind` is the class,
-- and the model rides on `agent_sessions.model` (now actually written --
-- see store.update_session_model). Pick a model per session with
-- `--model`, not by adding provider rows.
