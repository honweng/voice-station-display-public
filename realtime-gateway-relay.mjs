#!/usr/bin/env node
// Bounded local audio bridge for Gateway Talk. Never prints credentials or transcripts.
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync, readdirSync } from "node:fs";
import { createInterface } from "node:readline";
import { homedir } from "node:os";
import { delimiter, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const distDir = process.env.OPENCLAW_GATEWAY_CLIENT_DIST || join(homedir(), ".openclaw", "git-install", "openclaw", "dist");
const sessionKey = process.env.OPENCLAW_SESSION_KEY || "agent:main:voice-station";
async function loadGatewayClient() {
  const explicit = process.env.OPENCLAW_GATEWAY_CLIENT_MODULE;
  if (explicit) {
    const module = await import(pathToFileURL(resolve(explicit)).href);
    if (typeof module.GatewayClient !== "function") {
      throw new Error("OPENCLAW_GATEWAY_CLIENT_MODULE does not export GatewayClient");
    }
    return module.GatewayClient;
  }
  const candidates = readdirSync(distDir).filter((name) =>
    name.startsWith("client-") && name.endsWith(".mjs"),
  );
  for (const name of candidates) {
    const path = join(distDir, name);
    // Avoid loading unrelated bundles. Validate the actual export after import.
    if (!readFileSync(path, "utf8").includes("GatewayClient")) continue;
    try {
      const module = await import(pathToFileURL(resolve(path)).href);
      if (typeof module.GatewayClient === "function") return module.GatewayClient;
    } catch {
      // An unrelated or incompatible candidate must not prevent trying the rest.
    }
  }
  throw new Error("could not locate GatewayClient; set OPENCLAW_GATEWAY_CLIENT_MODULE to its module path");
}
const GatewayClient = await loadGatewayClient();
if (process.argv.includes("--check-client")) {
  console.log("GatewayClient export available");
  process.exit(0);
}

// User services may not inherit the npm global bin directory.
const npmBin = process.env.OPENCLAW_NPM_BIN || join(homedir(), ".npm-global", "bin");
process.env.PATH = npmBin + delimiter + (process.env.PATH || "/usr/bin:/bin");
let token = process.env.OPENCLAW_GATEWAY_TOKEN || "";
if (!/^[A-Za-z0-9_-]{40,}$/.test(token)) {
  const tokenResult = spawnSync("script", ["-qec", "openclaw gateway auth-token --show", "/dev/null"], { encoding: "utf8" });
  const tokenLines = (tokenResult.stdout || "").replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").split(/\r?\n/).map((line) => line.trim());
  const tokens = tokenLines.filter((line) => /^[A-Za-z0-9_-]{40,}$/.test(line));
  token = tokenLines.length && tokens.length === 1 ? tokens[0] : "";
  if (tokenResult.status !== 0 || !token) throw new Error("could not obtain local Gateway token");
}

let helloResolve;
let helloReject;
let handshakeSettled = false;
let supportsDetachDisposition = false;
let closing = false;
const seenGatewayEvents = new Set();
const helloPromise = new Promise((resolve, reject) => { helloResolve = resolve; helloReject = reject; });
const client = new GatewayClient({
  url: process.env.OPENCLAW_GATEWAY_URL || "ws://127.0.0.1:18789",
  token,
  clientName: "cli",
  clientDisplayName: "Pi Voice Station",
  clientVersion: "isolated-project",
  platform: process.platform,
  mode: "cli",
  role: "operator",
  scopes: ["operator.read", "operator.talk", "operator.sessions.write"],
  instanceId: randomUUID(),
  minProtocol: 4,
  maxProtocol: 4,
  caps: ["ultrafast"],
  onHelloOk: (payload) => {
    handshakeSettled = true;
    supportsDetachDisposition = payload?.features?.capabilities?.includes("talk-session-close-disposition") === true;
    const eventNames = Array.isArray(payload?.features?.events) ? payload.features.events : [];
    process.stderr.write("relay: Gateway hello events=" + eventNames.length +
      " hasTalkEvent=" + eventNames.includes("talk.event") + "\n");
    helloResolve(payload);
  },
  onClose: (details) => {
    if (!handshakeSettled) helloReject(new Error("Gateway closed before handshake (" + (details?.reason || "unknown reason") + ")"));
    else if (!closing) process.stderr.write("relay: Gateway connection closed unexpectedly\n");
  },
  onEvent: (event) => {
    const eventName = typeof event?.event === "string" ? event.event : "<missing>";
    const talkEvent = event?.payload?.talkEvent || {};
    const talkEventType = talkEvent.type;
    const turnId = talkEvent.turnId || talkEvent.payload?.turnId || event?.payload?.turnId;
    if (typeof turnId === "string" && turnId) activeTurnId = turnId;
    if (!seenGatewayEvents.has(eventName)) {
      seenGatewayEvents.add(eventName);
      const payloadKeys = event?.payload && typeof event.payload === "object"
        ? Object.keys(event.payload).join(",") : "";
      process.stderr.write("relay: Gateway event name=" + eventName +
        " payloadKeys=" + payloadKeys +
        (typeof talkEventType === "string" ? " talkEventType=" + talkEventType : "") + "\n");
    }
    if (eventName === "talk.event") {
      process.stdout.write(JSON.stringify({ type: "talk.event", payload: event.payload }) + "\n");
      if (["turn.ended", "turn.cancelled", "output.audio.done"].includes(talkEventType)) {
        activeTurnId = undefined;
      }
    } else if ((eventName === "agent" || eventName === "chat") &&
               event?.payload?.sessionKey === sessionKey) {
      process.stdout.write(JSON.stringify({ type: "gateway.event", event: eventName, payload: event.payload }) + "\n");
    }
  },
});

client.start();
let sessionId;
let activeTurnId;
let rl;
const request = async (method, params, timeoutMs = 30000) => client.request(method, params, { timeoutMs });
const closeSession = async () => {
  if (!sessionId || closing) return;
  closing = true;
  const params = { sessionId, ...(supportsDetachDisposition ? { disposition: "detach" } : {}) };
  try { await request("talk.session.close", params, 10000); } catch {}
};
try {
  let helloTimer;
  try {
    await Promise.race([
      helloPromise,
      new Promise((_, reject) => { helloTimer = setTimeout(() => reject(new Error("Gateway handshake timeout")), 10000); }),
    ]);
  } finally { clearTimeout(helloTimer); }

  const create = await request("talk.session.create", {
    sessionKey,
    provider: "openai",
    model: "gpt-live-1.1-codex",
    voice: process.env.OPENCLAW_TALK_VOICE || undefined,
    mode: "realtime",
    transport: "gateway-relay",
    brain: "agent-consult",
  });
  sessionId = create.sessionId || create.voiceSessionId || create.relaySessionId;
  if (!sessionId) throw new Error("Gateway did not return a Talk session id");
  process.stdout.write(JSON.stringify({ type: "ready", sessionId, audio: create.audio, resolvedVoice: create.voice ?? null }) + "\n");

  rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    if (!line.trim()) continue;
    const frame = JSON.parse(line);
    if (frame.type === "audio") {
      await request("talk.session.appendAudio", {
        sessionId,
        audioBase64: frame.audioBase64,
        timestamp: frame.timestamp ?? Date.now(),
      }, 30000);
      process.stdout.write(JSON.stringify({ type: "audioAccepted" }) + "\n");
    } else if (frame.type === "cancelOutput") {
      if (!activeTurnId) {
        process.stdout.write(JSON.stringify({ type: "outputCancelResult", result: "idle" }) + "\n");
        continue;
      }
      try {
        const result = await request("talk.session.cancelOutput", { sessionId, turnId: activeTurnId }, 5000);
        const outcome = typeof result === "string" ? result :
          (result?.result || result?.status || result?.outcome || "unknown");
        process.stdout.write(JSON.stringify({ type: "outputCancelResult", result: outcome }) + "\n");
      } catch (error) {
        process.stdout.write(JSON.stringify({ type: "outputCancelResult", result: "error" }) + "\n");
        process.stderr.write("relay: Gateway output cancellation failed (" +
          (error instanceof Error ? error.message : String(error)) + ")\n");
      }
    } else if (frame.type === "close") {
      await closeSession();
      process.stdout.write(JSON.stringify({ type: "closed" }) + "\n");
      break;
    }
  }
} catch (error) {
  process.stderr.write("relay: " + (error instanceof Error ? error.message : String(error)) + "\n");
  process.exitCode = 1;
} finally {
  rl?.close();
  await closeSession();
  client.stop();
}
