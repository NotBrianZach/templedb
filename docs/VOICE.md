# TempleDB Voice

A single-user, foreground browser conversation with speech input, spoken replies, an editable text input and a running transcript. The browser handles recognition and speech synthesis. TempleDB runs the selected backend on your machine.

## Start locally

From a checkout with this change, try the included fake provider first.

```sh
nix build .
./result/bin/templedb ai voice --provider fake
```

Open the private link printed in your terminal. Tap Talk, allow microphone access and say “hello”. Finish ends the current utterance. Interrupt stops speech and starts listening. Stop cancels the current turn. Hands-free restarts recognition after playback. No speech or an error pauses the loop. Switching tabs stops capture. Use keyboard dictation or text when a browser lacks recognition.

## Choose the models

```sh
templedb ai voice --provider claude-code --provider chatgpt --provider openrouter
templedb ai voice --provider openrouter --project bza --model openai/gpt-4o-mini
```

Run only one command at a time on the default port. With multiple providers, select one in the browser. Switching clears the conversation. With one provider, --model overrides its default.

- **claude-code** invokes the installed Claude Code CLI in print mode with built-in tools disabled, strict MCP configuration and no session persistence. Check your local login and billing settings. API credentials and organization policies can affect which account pays.
- **chatgpt** runs Codex CLI with its existing login. Use `codex login` and choose ChatGPT if eligible. The CLI must support ephemeral runs and ignoring user configuration. It uses a temporary directory, read-only sandbox and disabled shell feature. This does not connect to ChatGPT's voice service, chat history or memory.
- **openrouter** reuses the Temple Agent provider, including its existing key lookup order. OPENROUTER_API_KEY overrides stored secrets. Project selection influences key lookup and does not attach project files. Check the active key before using metered models.
- **fake** uses canned replies and requires no model credentials.

The CLI adapters wait for a finished response. OpenRouter streams partial replies. The client speaks sentence-sized chunks. This version takes turns and supports tap-to-interrupt. It cannot hear someone speaking over playback. Mobile background and lock-screen capture are outside this release.

## Android over a tailnet

On the host, inspect existing services first. Choose an unused HTTPS port permitted by your tailnet policy. These examples assume 8443 is free, and that the local bridge can use 8423.

```sh
tailscale serve status
ss -ltn
tailscale serve --https=8443 http://127.0.0.1:8423
```

Leave Serve running in that terminal. Follow any Tailscale prompt to enable HTTPS. In a second terminal use the exact HTTPS origin it printed, including the port. Replace the example host.

```sh
templedb ai voice --provider claude-code --provider chatgpt --provider openrouter \
  --tailnet-origin https://machine.example.ts.net:8443
```

Open the complete private link printed by TempleDB on your connected phone. Allow microphone and audio. Keep the tab visible. If speech playback is blocked, try tapping Talk first or use text. The hostname must match the certificate. The bridge accepts loopback and the configured ts.net hostname. Use Tailscale Serve with restricted tailnet access. Never enable public Funnel for this service. Stop both foreground processes with Ctrl+C when finished.

## Privacy and operation

The link fragment is a bearer secret. Share it only with yourself. It is removed from the address bar after load and held in page memory. Reload by opening the private link again. Restart the bridge to rotate it. Anyone with the link and network access can use the enabled providers under your account. Use a trusted device and review the local CLI environment and hooks.

The browser or OS may send audio to its own speech service. The bridge receives text. The visible transcript lives in the tab. At most eight previous completed exchanges are sent with each turn, trimmed further for size. New chat clears the tab's transcript. This bridge does not write AgentService sessions. Provider retention, local CLI logs and billing still apply. Cancellation is best effort and cannot recall text already sent.

## Extend and test

Register a trusted factory in src/agent/voice.py BACKENDS. Each turn gets a fresh BaseProvider instance. Implement start, send, cancel and cleanup. Emit assistant.delta followed by run.completed or run.failed. Use a conversation-only provider. The client cannot choose a command, URL, executable or project.

```sh
nix develop -c env PYTHONPATH=src python -m unittest discover -s tests -p test_voice.py
node --test tests/voice.test.mjs
```

Manually verify microphone permission denial, headset playback, stopping a slow reply, changing provider and a second turn on Android. Check the selected CLI's billing and login before a real turn.

References: [Tailscale Serve](https://tailscale.com/kb/1312/serve), [Claude Code CLI](https://code.claude.com/docs/en/cli-reference), [Codex authentication](https://developers.openai.com/codex/auth/), [browser speech recognition](https://developer.mozilla.org/en-US/docs/Web/API/SpeechRecognition).
