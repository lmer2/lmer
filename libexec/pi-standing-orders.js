// pi extension: hand a Ratchet its standing orders back after a compaction (issue 818).
//
// Loaded by pi-runner.sh with `-e`; it does nothing outside a Ratchet session
// (LMER_SESSION_KIND=assistant, not a fan-out child, platform URL and credential set).
// That gate is the environment only: a pi a Ratchet starts by hand through pi-runner.sh
// inherits it, unlike the hook, which also checks the process tree.
// On session_compact it reads GET /api/assistant/instructions/resend, the block the
// claude and codex hook prints (hooks/standing_orders.py), or keeps the pointer line
// when that read fails. pi has no hook output that becomes context, and a system
// message a `context` handler adds lasts one request, so the block is added as a
// system message to every request until a new session; a later compaction replaces it.
// It is read again before each run, so a change since the compaction reaches the next
// run (within one run the copy read at its start is sent).
// See docs/PLATFORM-QUICKSTART.md, "Standing orders after a compaction".

const ROUTE = "/api/assistant/instructions/resend";
// The same line lmer_platform.standing_orders.POINTER serves; a test keeps them equal.
export const POINTER = "[lmer platform] Your context was compacted. Re-read your standing orders now: "
  + "lmer-ctl orders get";
const TIMEOUT_MS = 5000;
// As the Python hook: a reply this large is not the block.
const MAX_REPLY_BYTES = 64 * 1024;

function truthy(value) {
  return ["1", "true", "yes"].includes(String(value || "").trim().toLowerCase());
}

function present(value) {
  return String(value || "").trim() !== "";
}

export function isRatchet(env) {
  return env.LMER_SESSION_KIND === "assistant" && !truthy(env.LMER_FANOUT_CHILD)
    && present(env.LMER_PLATFORM_URL) && present(env.LMER_PLATFORM_SECRET);
}

export async function fetchBlock(env, fetchImpl = globalThis.fetch) {
  try {
    const reply = await fetchImpl(String(env.LMER_PLATFORM_URL).trim().replace(/\/+$/, "") + ROUTE, {
      headers: { Authorization: `Bearer ${String(env.LMER_PLATFORM_SECRET).trim()}` },
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (!reply.ok) return POINTER;
    const raw = await reply.text();
    if (Buffer.byteLength(raw, "utf8") > MAX_REPLY_BYTES) return POINTER;
    const text = JSON.parse(raw)?.text;
    return typeof text === "string" && text.trim() ? text : POINTER;
  } catch {
    return POINTER;
  }
}

export default function (pi, env = process.env, fetchImpl = globalThis.fetch) {
  if (!isRatchet(env)) return;
  // The message is rebuilt only when the text changes, so an unchanged block is byte-identical
  // on every request and the provider can keep caching the conversation behind it.
  let message = null;
  function keep(text) {
    if (message?.content !== text) message = { role: "system", content: text, timestamp: Date.now() };
  }
  pi.on("session_start", async () => { message = null; });
  pi.on("session_compact", async () => { keep(await fetchBlock(env, fetchImpl)); });
  pi.on("before_agent_start", async () => {
    if (message) keep(await fetchBlock(env, fetchImpl));
    return undefined;
  });
  pi.on("context", async (event) => {
    if (!message) return undefined;
    return { messages: [{ ...message }, ...event.messages] };
  });
}
