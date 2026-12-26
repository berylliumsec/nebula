// The app's TypeScript configuration has no Node types; these tests run in Node.
// @ts-expect-error See above.
import { EventEmitter } from "node:events";
// @ts-expect-error See above.
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
// @ts-expect-error See above.
import { tmpdir } from "node:os";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
// @ts-expect-error Electron's main-process module is intentionally plain JavaScript.
import { boundedHandshake, coreEnvironment, loadDeviceId } from "../../electron/startup.mjs";

const frame = { protocol: "nebula-desktop-runtime-v1", host: "127.0.0.1", port: 1234, ipc_token: "x".repeat(43) };

it("passes the session bus to Core and drops unlisted variables", () => {
  expect(coreEnvironment({ DBUS_SESSION_BUS_ADDRESS: "unix:path=/run/user/1/bus", HOME: "/h", UNLISTED: "x" }))
    .toEqual({ DBUS_SESSION_BUS_ADDRESS: "unix:path=/run/user/1/bus", HOME: "/h" });
});

describe("desktop handshake", () => {
  function connector() {
    return Object.assign(new EventEmitter(), { stdout: Object.assign(new EventEmitter(), { resume() {} }) });
  }

  it("accepts a frame that is read after the connector exited", async () => {
    const child = connector();
    const handshake = boundedHandshake(child);
    child.emit("exit", 0);
    child.stdout.emit("data", `${JSON.stringify(frame)}\n`);
    child.emit("close", 0);
    await expect(handshake).resolves.toEqual(frame);
  });

  it("reports a connector that ends without a frame", async () => {
    const child = connector();
    const handshake = boundedHandshake(child);
    child.emit("exit", 3);
    child.emit("close", 3);
    await expect(handshake).rejects.toThrow("Core exited before handshake (3).");
  });

  it("stops waiting at its time limit", async () => {
    await expect(boundedHandshake(connector(), 10)).rejects.toThrow("in 0.01 seconds");
  });
});

describe("desktop identity", () => {
  let directory: string;
  beforeEach(async () => { directory = await mkdtemp(`${tmpdir()}/nebula-electron-`); });
  afterEach(() => rm(directory, { recursive: true, force: true }));

  it.each(["", "{ torn", "null", '{"deviceId":7}'])("replaces a damaged file (%j) and keeps the new identity", async (damaged) => {
    const file = `${directory}/electron-device.json`;
    await writeFile(file, damaged);
    const id = await loadDeviceId(file);
    expect(id).toMatch(/^desktop-/);
    expect(await loadDeviceId(file)).toBe(id);
    expect(JSON.parse(await readFile(file, "utf8"))).toEqual({ deviceId: id });
    expect(await readdir(directory)).toEqual(["electron-device.json"]);
  });
});
