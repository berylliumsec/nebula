import { randomBytes } from "node:crypto";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

export const bootstrapProtocol = "nebula-desktop-runtime-v1";
// Every start checks the runtime bundle and the first one also copies it. The
// Tauri shell allows the same time (STARTUP_TIMEOUT in sidecar.rs).
const handshakeTimeoutMs = 240_000;

const environmentKeys = new Set([
  "HOME", "USERPROFILE", "PATH", "LANG", "LC_ALL", "TZ", "DISPLAY", "WAYLAND_DISPLAY",
  "XAUTHORITY", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "PYENV_ROOT", "PYENV_VERSION",
  // Core reaches the operating-system keyring over the session bus on Linux.
  "DBUS_SESSION_BUS_ADDRESS",
  "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY",
  "OPENROUTER_API_KEY", "ORCAROUTER_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY",
  "HF_TOKEN", "DOCKER_HOST", "CONTAINER_HOST", "NEBULA_PLAYWRIGHT_EXECUTABLE",
  "PLAYWRIGHT_BROWSERS_PATH", "NEBULA_MITMDUMP_EXECUTABLE", "NEBULA_SECURITY_PROXY_ADDON",
]);

export function coreEnvironment(environment) {
  return Object.fromEntries(Object.entries(environment).filter(([key]) => environmentKeys.has(key)));
}

/** This desktop's saved identity; a missing or damaged file gets a new one. */
export async function loadDeviceId(file) {
  let saved = "";
  try {
    saved = await readFile(file, "utf8");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  try {
    const value = JSON.parse(saved);
    if (typeof value.deviceId === "string" && /^desktop-[a-zA-Z0-9_-]{12,}$/.test(value.deviceId)) return value.deviceId;
  } catch { /* An empty or torn file holds no identity to keep. */ }
  const id = `desktop-${randomBytes(18).toString("base64url")}`;
  await mkdir(dirname(file), { recursive: true, mode: 0o700 });
  // Written aside and renamed, so an interrupted write cannot tear the file.
  const temporary = `${file}.${process.pid}.tmp`;
  await writeFile(temporary, JSON.stringify({ deviceId: id }), { mode: 0o600 });
  await rename(temporary, file);
  return id;
}

export function boundedHandshake(child, timeoutMs = handshakeTimeoutMs) {
  return new Promise((resolveHandshake, reject) => {
    let buffer = "";
    const timer = setTimeout(() => reject(new Error(`Core did not complete its desktop handshake in ${timeoutMs / 1000} seconds.`)), timeoutMs);
    const fail = (error) => { clearTimeout(timer); reject(error); };
    child.once("error", fail);
    // Not "exit": that can arrive before the frame the connector printed is read.
    child.once("close", (code) => fail(new Error(`Core exited before handshake (${code}).`)));
    child.stdout.on("data", (chunk) => {
      buffer += chunk.toString("utf8");
      if (buffer.length > 16_384) return fail(new Error("Core handshake exceeded its size limit."));
      const newline = buffer.indexOf("\n");
      if (newline < 0) return;
      clearTimeout(timer);
      child.stdout.removeAllListeners("data");
      child.stdout.resume();
      try {
        const value = JSON.parse(buffer.slice(0, newline));
        if (value.protocol !== bootstrapProtocol || value.host !== "127.0.0.1" ||
            !Number.isInteger(value.port) || value.port < 1 || value.port > 65535 ||
            typeof value.ipc_token !== "string" || value.ipc_token.length < 32) {
          throw new Error("Core returned an invalid desktop handshake.");
        }
        resolveHandshake(value);
      } catch (error) { reject(error); }
    });
  });
}
