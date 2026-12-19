# Temple Agent local broker

The broker is the next ownership layer for Temple Agent.

It keeps the existing JSON-lines protocol and `AgentService`, but moves their
lifetime out of an Emacs buffer. A client can disconnect without destroying the
provider object or active-run state.

## Commands

Run in the foreground:

```bash
templedb ai agent broker serve
```

Check it:

```bash
templedb ai agent broker status
```

Stop it:

```bash
templedb ai agent broker stop
```

Override the Unix socket path with `--socket PATH`.

Default socket:

- `$XDG_RUNTIME_DIR/templedb/agent.sock` when XDG runtime state exists;
- otherwise `~/.local/state/templedb/agent.sock`.

The socket and pid file are mode 0600; their directory is made private where
possible.

## What this PR does not change

Emacs still launches its stdio child by default. This PR is deliberately
additive: it proves the shared-service transport before switching the primary
client over.

The broker reuses `ProtocolServer` and the same request/event vocabulary.
There is no second agent API.

## Ownership rule

A stdio `ProtocolServer` owns a private `AgentService` and performs recovery
at startup.

A broker owns one shared `AgentService`; each socket connection gets a
`ProtocolServer` facade with recovery disabled. Recovery therefore happens
once per broker process, not every time a client attaches.

Client event callbacks are explicitly removed when a connection closes so a
long-lived broker does not accumulate dead socket writers.

## Next step

Switch Emacs from spawning one `serve --stdio` process per buffer to:

1. connect to the broker if present;
2. optionally start it if absent;
3. subscribe to the same event stream;
4. fall back to stdio during migration.

That cutover should be a separate PR so the transport foundation can be tested
without changing the existing interactive path at the same time.
