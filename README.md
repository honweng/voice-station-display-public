# Local Voice Station and Display

This project turns a Raspberry Pi into a small voice station. It listens locally for a wake phrase, captures speech after wake, relays a conversation through OpenClaw Gateway Talk, and can show a simple animated status on an optional USB display.

The repository is a portable starting point, not a copy of one particular machine’s setup. It leaves out Gateway workspaces, credentials, recordings, wake-word models, and machine-specific audio settings. Project files are released under the [MIT License](LICENSE); separately installed models and third-party components remain subject to their own terms.

## What’s here

- `wake-bridge-native.py`, `wake-bridge.py`, and `native-duplex.py` handle the bridge lifecycle, wake handoff, microphone capture, and audio playback.
- `realtime-gateway-relay.mjs` connects the bridge to OpenClaw Gateway Talk.
- `speech_capture.py`, `realtime-capture.py`, and `realtime_audio_events.py` provide audio and event helpers.
- `wake-word-detector.py` runs offline keyword spotting with Sherpa-ONNX.
- `neon/boot-preview/` contains the USB display renderer, with both Robot and Fox (`neon_fox`) themes and their startup images.
- `tests/` holds unit and protocol tests; `service-template/` has portable systemd user-unit examples.

## Hardware and dependencies

You’ll need a Linux system (a Raspberry Pi works well), Python 3.12 or later, Node.js compatible with the installed OpenClaw Gateway client, ALSA tools (`arecord` and `aplay`), and a microphone/speaker device.

The reference speakerphone is an **EMEET OfficeCore M0 Plus**. On the reference setup it appears as ALSA card `Plus`, device 0; other systems may use different device names.

The reference display is a **TURZX/Turing 3.5-inch Rev A USB serial panel**, 480 × 320 pixels in RGB565. The renderer supports both the Robot and Fox (`neon_fox`) themes; choose one with the display service’s `--theme` option. Check the panel revision before using this driver: a matching USB ID by itself doesn’t prove that the protocol is compatible.

Full-frame updates over USB serial are relatively slow, so the animation may look less fluid than it would on a normal monitor. The renderer keeps the update rate bounded and slows it further when idle or asleep, rather than trying to push frames continuously. Actual throughput depends on the panel firmware and USB connection; performance hasn’t been verified on every compatible panel.

The Python dependencies are `numpy`, `sherpa-onnx`, `Pillow`, and `pyserial`; install them in a project virtual environment using `requirements.txt`. The wake-word model is downloaded separately: `setup-wake-words.sh` fetches the upstream GigaSpeech Zipformer model and builds the generated `keywords.txt` from the generic phrase in `keywords_raw.txt`. See [Wake-word setup and tuning](WAKE_WORD_SETUP.md) for the reference settings, detection flow, and phrase-tuning notes. Check the model’s upstream licensing terms before using it. Optional sound cues aren’t included; you can add appropriately licensed WAV files or run without them.

## Setting up OpenClaw

OpenClaw can run on the Pi itself or on another host reachable from it. The relay looks up its Gateway token through the local CLI command `openclaw gateway auth-token --show`. It also needs an OpenClaw build that provides the Talk methods and events used here—including `talk.session.create`, `talk.session.appendAudio`, session close, and Talk events—and the corresponding Node client bundle.

If the relay can’t find the Node client automatically, point it to the installed OpenClaw build with `OPENCLAW_GATEWAY_CLIENT_DIST` or `OPENCLAW_GATEWAY_CLIENT_MODULE`. If the `openclaw` executable isn’t on the usual path, `OPENCLAW_NPM_BIN` can point to the directory containing it.

Configure a Talk-capable agent, provider, and model, and make sure the Gateway allows the relay’s Talk/session scopes. The bridge reads `OPENCLAW_GATEWAY_URL` and `OPENCLAW_SESSION_KEY`; `OPENCLAW_TALK_VOICE` is optional. These settings can live in a protected service environment file. A dedicated session key is a better fit than reusing an interactive session.

Before enabling the services, check the local audio devices with `arecord -l` and `aplay -l`, then set `VOICE_CAPTURE_DEVICE` and `VOICE_PLAYBACK_DEVICE` accordingly. Adjust the service templates for the checkout path, create a virtual environment, install the requirements, and configure the wake-word model. It’s worth running the bridge and tests in the foreground before handing startup over to systemd.

The example below is a JSON5 fragment for `~/.openclaw/openclaw.json`, not a complete configuration file. Add it to your existing config and replace the example agent, model, and voice with values available in your installation and account. Set up provider authentication using the method supported by your OpenClaw version.

```json5
{
  talk: {
    agentId: "main",
    realtime: {
      provider: "openai",
      model: "gpt-live-1.1-codex",
      speakerVoice: "juniper",
      mode: "realtime",
      transport: "gateway-relay",
      brain: "agent-consult",
      instructions: "Speak naturally and keep spoken replies concise.",
    },
  },
}
```

Talk settings, providers, and available models change across OpenClaw releases and can depend on the account. Check the configuration reference for the version you’re running and validate the merged config before applying it.

This station uses the `main` agent for Talk. To let that same agent search relevant context from its other recognized private conversations, add this memory setting to the OpenClaw config:

```json5
{
  agents: {
    entries: {
      main: {
        memory: {
          search: {
            rememberAcrossConversations: true,
          },
        },
      },
    },
  },
}
```

With this setting, OpenClaw can search relevant context from the `main` agent’s other recognized private conversations. It does not make earlier conversation details automatically available in every voice turn. When context matters, explicitly ask the station to search memory—for example, “Search in Memory for what we decided about the display refresh workaround.” Recall depends on the configured memory provider and remains limited to OpenClaw’s private-conversation boundaries.

## Known limitations

- **Identity:** The voice station has continued to identify itself as ChatGPT despite the configured Talk instructions and agent identity. This can make spoken replies misrepresent which assistant is responding. OpenClaw [PR #199052](https://github.com/openclaw/openclaw/pull/199052) addresses configured instructions being ignored on ChatGPT GPT-Live routes; it was open and unmerged when checked on 2026-12-19. This project hasn’t verified that branch or a release containing it, so identity remains unresolved until a fix is available and tested with the target Gateway and provider.
- **Earlier conversation context:** The station does not reliably bring details forward from earlier conversations, so follow-ups may lack prior decisions or facts. A workaround is to enable cross-conversation memory recall as shown above and explicitly ask it to “Search in Memory” for the relevant topic. Recall is still bounded and is not a full transcript/history guarantee.
- In the tested build, GPT-Live Gateway relay sessions rejected `talk.realtime.consultRouting: "force-agent-consult"`. A separate change, [PR #201700](https://github.com/openclaw/openclaw/pull/201700), was closed without merging and explicitly left forced routing for GPT-Live gateway-relay unchanged.
- Earlier synthetic tests didn’t exercise the physical microphone and speaker. End-to-end audio and barge-in still need checking on the target hardware.

## Checks

From the project root:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s neon/boot-preview -p 'test_*.py' -v
node --check realtime-gateway-relay.mjs
```
