import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

FAKE_CLIENT = """
class GatewayClient {
  constructor(options) {
    if (!process.env.PATH.split(":").includes(process.env.OPENCLAW_NPM_BIN)) throw Error("missing npm bin");
    this.options = options;
  }
  start() { queueMicrotask(() => this.options.onHelloOk({features: {capabilities: ["talk-session-close-disposition"], events: ["talk.event"]}})); }
  stop() {}
  async request(method, params) {
    if (method === "talk.session.create") return {sessionId: "test-session", voice: ""};
    if (method === "talk.session.appendAudio") {
      this.options.onEvent({event: "talk.event", payload: {talkEvent: {type: "output.audio.delta", turnId: "turn-1"}}});
      this.options.onEvent({event: "chat", payload: {sessionKey: "agent:main:test", state: "final"}});
      this.options.onEvent({event: "chat", payload: {sessionKey: "agent:other:test", state: "final"}});
      return {};
    }
    if (method === "talk.session.cancelOutput") {
      if (params.turnId !== "turn-1") throw Error("wrong turn");
      return {status: "cancelled"};
    }
    if (method === "talk.session.close") {
      if (params.disposition !== "detach") throw Error("wrong disposition");
      return {};
    }
    throw Error("unexpected method");
  }
}
class GatewayClientRequestError extends Error {}
export { GatewayClientRequestError, GatewayClient };
"""


class RelayProtocolTests(unittest.TestCase):
    def test_fake_gateway_forward_cancel_and_close(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                self.check_fake_gateway(explicit)

    def check_fake_gateway(self, explicit):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / ("custom-module.mjs" if explicit else "client-fake.mjs")
            module.write_text(FAKE_CLIENT)
            env = dict(os.environ, OPENCLAW_GATEWAY_CLIENT_DIST=directory,
                       OPENCLAW_NPM_BIN=directory,
                       OPENCLAW_GATEWAY_TOKEN="x" * 48, OPENCLAW_SESSION_KEY="agent:main:test")
            env.pop("OPENCLAW_GATEWAY_CLIENT_MODULE", None)
            if explicit:
                env["OPENCLAW_GATEWAY_CLIENT_MODULE"] = str(module)
            frames = [{"type": "audio", "audioBase64": "AAAA"},
                      {"type": "cancelOutput"}, {"type": "close"}]
            result = subprocess.run(
                ["node", str(ROOT / "realtime-gateway-relay.mjs")],
                input="".join(json.dumps(frame) + "\n" for frame in frames),
                text=True, capture_output=True, timeout=15, env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(events[0]["type"], "ready")
        self.assertTrue(any(e["type"] == "talk.event" for e in events))
        chats = [e for e in events if e["type"] == "gateway.event"]
        self.assertEqual([e["payload"]["sessionKey"] for e in chats], ["agent:main:test"])
        self.assertIn({"type": "outputCancelResult", "result": "cancelled"}, events)
        self.assertEqual(events[-1]["type"], "closed")
        self.assertNotIn("x" * 48, result.stdout + result.stderr)

    def test_explicit_module_requires_gateway_client(self):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "invalid.mjs"
            module.write_text("export const unrelated = true;")
            env = dict(os.environ, OPENCLAW_GATEWAY_CLIENT_MODULE=str(module))
            result = subprocess.run(["node", str(ROOT / "realtime-gateway-relay.mjs")],
                                    text=True, capture_output=True, timeout=15, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not export GatewayClient", result.stderr)


if __name__ == "__main__":
    unittest.main()
