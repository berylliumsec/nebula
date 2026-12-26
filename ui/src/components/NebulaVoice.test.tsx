import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { NebulaVoice } from "./NebulaVoice";

class FakeChannel extends EventTarget {
  readyState = "open";
  sent: Array<Record<string, unknown>> = [];
  send(value: string) { this.sent.push(JSON.parse(value)); }
  close() { this.readyState = "closed"; this.dispatchEvent(new Event("close")); }
  emit(value: Record<string, unknown>) { this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(value) })); }
}

class FakePeer extends EventTarget {
  static latest: FakePeer;
  static energy = 0;
  channel = new FakeChannel();
  iceGatheringState = "complete";
  connectionState = "connected";
  localDescription = { sdp: "v=0\r\nclient-offer" };
  remoteDescription?: RTCSessionDescriptionInit;
  constructor() { super(); FakePeer.latest = this; }
  createDataChannel() { return this.channel; }
  addTrack() { return {}; }
  async createOffer() { return { type: "offer", sdp: "v=0\r\nclient-offer" }; }
  async setLocalDescription() {}
  async setRemoteDescription(value: RTCSessionDescriptionInit) { this.remoteDescription = value; }
  async getStats() { return { forEach: (visit: (value: Record<string, unknown>) => void) => visit({ type: "inbound-rtp", kind: "audio", totalAudioEnergy: FakePeer.energy }) }; }
  close() {}
}

const microphoneTrack = { enabled: true, stop: vi.fn() };
const microphone = { getTracks: () => [microphoneTrack], getAudioTracks: () => [microphoneTrack] } as unknown as MediaStream;
const roster = {
  project: { id: "project", name: "Project" },
  chats: [{ id: "chat", title: "Surface review", backend: "harness", model: "model", state: "working", url: "/chat" }],
  missions: [{ id: "mission", name: "Audit scope", status: "running", backend: "harness", updated_at: "now", url: "/mission" }],
  attention: [{ kind: "approval", action_id: "approval", owner_kind: "chat", owner_id: "chat", owner: "Code agent", summary: "write_file", url: "/chat" }],
  more_chats: false, more_missions: false,
};

describe("Butler Voice", () => {
  beforeEach(() => {
    FakePeer.energy = 0;
    microphoneTrack.enabled = true;
    vi.stubGlobal("RTCPeerConnection", FakePeer);
    Object.defineProperty(window, "isSecureContext", { configurable: true, value: true });
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia: vi.fn().mockResolvedValue(microphone) } });
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it("connects once, shows project work, and exits before the timeout", async () => {
    const user = userEvent.setup();
    const onDelegate = vi.fn().mockResolvedValue("Started a chat. Core saved it.");
    const onExit = vi.fn();
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
      getVoiceWorkDetail: vi.fn().mockResolvedValue({ id: "chat", title: "Surface review", url: "/chat", recent_messages: [{ role: "assistant", content: "Reviewing" }] }),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={onDelegate as unknown as (request: string) => Promise<string | undefined>} onExit={onExit} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledWith("project", "v=0\r\nclient-offer"));
    await act(async () => FakePeer.latest.channel.emit({ type: "session.started" }));
    expect(screen.getByRole("status", { name: "" })).toHaveTextContent("Listening");
    expect(screen.getByRole("dialog", { name: "Butler Voice" })).toBeVisible();
    expect(screen.getByText("Surface review")).toBeVisible();
    expect(screen.getByText("1 needs attention")).toBeVisible();
    expect(screen.getByText("write_file")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Surface review/ }));
    expect(await screen.findByText("Reviewing")).toBeVisible();
    await act(async () => {
      FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "Start a chat to review scope", start_ms: 1000, end_ms: 1700 });
      FakePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 1900, delegation: { id: "delegation_1", target: "client" } });
    });
    await waitFor(() => expect(onDelegate).toHaveBeenCalledWith("Start a chat to review scope"), { timeout: 3000 });
    await waitFor(() => expect(FakePeer.latest.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.commentary.append", delegation_id: "delegation_1", content: "Started a chat. Core saved it." })])));
    expect(onExit).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Exit voice mode" }));
    expect(FakePeer.latest.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    await act(async () => FakePeer.latest.channel.emit({ type: "session.closed" }));
    expect(onExit).toHaveBeenCalledOnce();
  });

  it("pauses after the configured quiet period, retains work, and resumes with a new Live session", async () => {
    vi.useFakeTimers();
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 10 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    const onExit = vi.fn();
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={onExit} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    const first = FakePeer.latest;
    act(() => first.channel.emit({ type: "session.started" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_500); });
    expect(first.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    act(() => first.channel.emit({ type: "session.closed" }));
    expect(screen.getByText("Paused after 10 seconds of quiet. Project work continues.")).toBeVisible();
    expect(screen.getByText("Surface review")).toBeVisible();
    expect(onExit).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Resume Voice" }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(api.startVoiceSession).toHaveBeenCalledTimes(2);
    expect(FakePeer.latest).not.toBe(first);
  });

  it("uses playback energy, not only transcripts, to defer auto-pause", async () => {
    vi.useFakeTimers();
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 10 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    const peer = FakePeer.latest;
    act(() => peer.channel.emit({ type: "session.started" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(9_500); });
    FakePeer.energy = 0.2;
    await act(async () => { await vi.advanceTimersByTimeAsync(1_500); });
    expect(peer.channel.sent).not.toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    await act(async () => { await vi.advanceTimersByTimeAsync(9_000); });
    expect(peer.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
  });

  it("mutes immediately and closes after current reply playback", async () => {
    vi.useFakeTimers();
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 20 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    const peer = FakePeer.latest;
    act(() => peer.channel.emit({ type: "session.output_transcript.delta", delta: "Speaking now" }));
    fireEvent.click(screen.getByRole("button", { name: "Turn microphone off" }));
    expect(microphoneTrack.enabled).toBe(false);
    expect(screen.getByRole("button", { name: "Microphone off" })).toBeDisabled();
    expect(peer.channel.sent).not.toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    await act(async () => { await vi.advanceTimersByTimeAsync(1_500); });
    expect(peer.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    act(() => peer.channel.emit({ type: "session.closed" }));
    expect(screen.getByText("Microphone off. Voice paused; project work continues.")).toBeVisible();
  });

  it("pauses slow delegated work and never speaks its late result into a replacement session", async () => {
    vi.useFakeTimers();
    let finishWork: (value: string) => void = () => undefined;
    const pending = new Promise<string>((resolve) => { finishWork = resolve; });
    const onDelegate = vi.fn().mockReturnValue(pending);
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 10 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={onDelegate} onExit={vi.fn()} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    const first = FakePeer.latest;
    act(() => {
      first.channel.emit({ type: "session.input_transcript.delta", delta: "Start a slow review", start_ms: 100, end_ms: 500 });
      first.channel.emit({ type: "session.delegation.created", offset_ms: 700, delegation: { id: "slow", target: "client" } });
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(onDelegate).toHaveBeenCalledWith("Start a slow review");
    await act(async () => { await vi.advanceTimersByTimeAsync(10_500); });
    expect(first.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    act(() => first.channel.emit({ type: "session.closed" }));
    fireEvent.click(screen.getByRole("button", { name: "Resume Voice" }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    const replacement = FakePeer.latest;
    await act(async () => finishWork("The slow review is saved."));
    expect(first.channel.sent).not.toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.commentary.append" })]));
    expect(replacement.channel.sent).not.toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.commentary.append" })]));
  });

  it("pauses on backgrounding and marks an unconfirmed close as a connection error", async () => {
    vi.useFakeTimers();
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 20 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    const first = FakePeer.latest;
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    expect(first.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    Object.defineProperty(document, "hidden", { configurable: true, value: false });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_100); });
    expect(screen.getByRole("alert")).toHaveTextContent("Could not confirm that GPT-Live closed");
    expect(screen.queryByText(/Voice paused; project work continues/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Resume Voice" }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    act(() => first.channel.emit({ type: "session.closed" }));
    expect(screen.getByRole("dialog", { name: "Butler Voice" })).toBeVisible();
    expect(FakePeer.latest).not.toBe(first);
  });

  it("does not label a reported connection loss as a confirmed pause", async () => {
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 20 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole("button", { name: "Turn microphone off" }));
    act(() => FakePeer.latest.channel.emit({ type: "session.closed", reason: "connection_lost" }));
    expect(screen.getByRole("alert")).toHaveTextContent("ended unexpectedly");
    expect(screen.queryByText("Microphone off. Voice paused; project work continues.")).not.toBeInTheDocument();
  });

  it("waits for a disconnected session to close before offering a replacement", async () => {
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer", auto_pause_seconds: 20 }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    const first = FakePeer.latest;
    act(() => {
      first.connectionState = "disconnected";
      first.dispatchEvent(new Event("connectionstatechange"));
    });
    expect(screen.queryByRole("button", { name: "Resume Voice" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pause Voice" }));
    expect(first.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    expect(api.startVoiceSession).toHaveBeenCalledOnce();
    act(() => first.channel.emit({ type: "session.closed", reason: "close_requested" }));
    fireEvent.click(screen.getByRole("button", { name: "Resume Voice" }));
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledTimes(2));
  });

  it("keeps captions on the latest exchange and persists prior direct speech as its own Butler turn", async () => {
    const onDelegate = vi.fn().mockResolvedValue("You said blue.");
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={onDelegate} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    await act(async () => {
      FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "My favorite color is blue.", start_ms: 100, end_ms: 700 });
      FakePeer.latest.channel.emit({ type: "session.output_transcript.delta", delta: "Okay.", start_ms: 750, end_ms: 900 });
      FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "What did I say?", start_ms: 2_000, end_ms: 2_600 });
      FakePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 2_800, delegation: { id: "follow_up", target: "client" } });
    });
    await waitFor(() => expect(onDelegate.mock.calls).toEqual([
      ["My favorite color is blue."], ["What did I say?"],
    ]), { timeout: 3_000 });
    expect(screen.getByText("What did I say?")).toBeVisible();
    expect(screen.queryByText(/My favorite color is blue\.What did I say/)).not.toBeInTheDocument();
  });

  it("saves speech captured while an earlier delegation runs even without another Live delegation", async () => {
    let finishFirst: (value: string) => void = () => {};
    const first = new Promise<string>((resolve) => { finishFirst = resolve; });
    const onDelegate = vi.fn().mockImplementationOnce(() => first).mockResolvedValue("The second turn is saved.");
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={onDelegate} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    await act(async () => {
      FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "Remember this first.", start_ms: 100, end_ms: 600 });
      FakePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 800, delegation: { id: "first", target: "client" } });
    });
    await waitFor(() => expect(onDelegate).toHaveBeenCalledWith("Remember this first."), { timeout: 3_000 });
    await act(async () => FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "And remember this second.", start_ms: 2_000, end_ms: 2_500 }));
    await act(async () => finishFirst("The first turn is saved."));
    await waitFor(() => expect(onDelegate.mock.calls).toEqual([
      ["Remember this first."], ["And remember this second."],
    ]), { timeout: 4_000 });
    await act(async () => FakePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 2_700, delegation: { id: "late_second", target: "client" } }));
    await waitFor(() => expect(FakePeer.latest.channel.sent).toEqual(expect.arrayContaining([
      expect.objectContaining({ delegation_id: "late_second", content: "The second turn is saved." }),
    ])), { timeout: 3_000 });
    expect(onDelegate).toHaveBeenCalledTimes(2);
  });

  const listen = async (onDelegate: ReturnType<typeof vi.fn>, onExit = vi.fn()) => {
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    const view = render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={onDelegate as unknown as (request: string) => Promise<string | undefined>} onExit={onExit} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    return { ...view, api };
  };
  const say = (delta: string, start_ms: number) => FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta, start_ms, end_ms: start_ms + 90 });

  it("gives Butler the whole of a long request", async () => {
    const onDelegate = vi.fn().mockResolvedValue("Saved.");
    await listen(onDelegate);
    const words = Array.from({ length: 220 }, (_, index) => `word${index} `);
    await act(async () => words.forEach((word, index) => say(word, index * 100)));
    await waitFor(() => expect(onDelegate).toHaveBeenCalledOnce(), { timeout: 4_000 });
    expect(onDelegate).toHaveBeenCalledWith(words.join("").trim());
  });

  it("saves speech when the voice view closes right after it", async () => {
    const onDelegate = vi.fn().mockResolvedValue("Saved.");
    const { unmount } = await listen(onDelegate);
    await act(async () => say("Pause the scan.", 100));
    unmount();
    await waitFor(() => expect(onDelegate.mock.calls).toEqual([["Pause the scan."]]));
    await new Promise((resolve) => setTimeout(resolve, 1_800));
    expect(onDelegate).toHaveBeenCalledOnce();
  });

  it("saves only what is still unsent when the view closes during a request", async () => {
    let finish: (value: string) => void = () => {};
    const onDelegate = vi.fn().mockImplementationOnce(() => new Promise<string>((resolve) => { finish = resolve; })).mockResolvedValue("Saved.");
    const { unmount } = await listen(onDelegate);
    await act(async () => say("First.", 100));
    await waitFor(() => expect(onDelegate).toHaveBeenCalledOnce(), { timeout: 4_000 });
    await act(async () => say("Second.", 5_000));
    unmount();
    expect(onDelegate).toHaveBeenCalledOnce();
    finish("Saved.");
    await waitFor(() => expect(onDelegate.mock.calls).toEqual([["First."], ["Second."]]));
  });

  it("saves speech when Exit is confirmed before the pause after it", async () => {
    const onDelegate = vi.fn().mockResolvedValue("Saved.");
    let close = () => {};
    const { unmount } = await listen(onDelegate, vi.fn(() => close()));
    close = unmount;
    await act(async () => say("Stop the goal.", 100));
    fireEvent.click(screen.getByRole("button", { name: "Exit voice mode" }));
    await act(async () => FakePeer.latest.channel.emit({ type: "session.closed" }));
    await waitFor(() => expect(onDelegate.mock.calls).toEqual([["Stop the goal."]]));
  });

  it("saves speech when voice reconnects right after it", async () => {
    const onDelegate = vi.fn().mockResolvedValue("Saved.");
    const { api } = await listen(onDelegate);
    await act(async () => say("Note this.", 100));
    await act(async () => FakePeer.latest.channel.emit({ type: "session.closed" }));
    fireEvent.click(screen.getByRole("button", { name: "Resume Voice" }));
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledTimes(2));
    expect(onDelegate.mock.calls).toEqual([["Note this."]]);
  });

  it("keeps the full-screen mode visible when microphone access needs HTTPS", async () => {
    Object.defineProperty(window, "isSecureContext", { configurable: true, value: false });
    const api = { getVoiceWorkRoster: vi.fn().mockResolvedValue({ ...roster, chats: [], missions: [] }) } as unknown as ApiClient;
    const onExit = vi.fn();
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={onExit} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("trusted HTTPS address");
    expect(screen.getByRole("dialog", { name: "Butler Voice" })).toBeVisible();
    expect(onExit).not.toHaveBeenCalled();
    expect(navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it("keeps the upstream session error after intentionally releasing its event channel", async () => {
    const api = {
      startVoiceSession: vi.fn().mockRejectedValue(new Error("GPT-Live rejected this offer. Check access and retry.")),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    expect(await screen.findByRole("alert")).toHaveTextContent("GPT-Live rejected this offer");
    expect(screen.getByRole("alert")).not.toHaveTextContent("event channel closed");
  });

  it("keeps speaker recovery visible when a spoken reply has no audio track", async () => {
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "Speaker output" })).toBeVisible();
    await act(async () => FakePeer.latest.channel.emit({ type: "session.output_transcript.delta", delta: "Hello there." }));
    expect(screen.getByText("Hello there.")).toBeVisible();
    expect(screen.getByRole("group", { name: "Speaker audio" })).toHaveTextContent("no speaker stream arrived");
    expect(screen.getByRole("button", { name: "Pause to reconnect" })).toBeVisible();
  });

  it("keeps live captions visible while long transcripts and input settings collapse independently", async () => {
    const user = userEvent.setup();
    let finishDelegation: (value: string) => void = () => undefined;
    const onDelegate = vi.fn().mockImplementation(() => new Promise<string>((resolve) => { finishDelegation = resolve; }));
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={onDelegate} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    await act(async () => FakePeer.latest.channel.emit({ type: "session.started" }));
    const input = screen.getByRole("button", { name: "Microphone input" });
    await user.click(input);
    expect(input).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("group", { name: "Microphone input" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Collapse input settings" }));
    expect(input).toHaveAttribute("aria-expanded", "false");
    expect(input).toHaveFocus();
    expect(screen.queryByRole("group", { name: "Microphone input" })).not.toBeInTheDocument();

    const caller = "First part of an extended request that no longer needs the whole screen. ".repeat(3) + "Please check the active goal now.";
    const assistant = "Earlier response detail that should be available on demand. ".repeat(3) + "I am checking the active goal.";
    await act(async () => {
      FakePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: caller, start_ms: 1000, end_ms: 1700 });
      FakePeer.latest.channel.emit({ type: "session.output_transcript.delta", delta: assistant });
    });
    const callerToggle = screen.getByRole("button", { name: "Show full You transcript" });
    const assistantToggle = screen.getByRole("button", { name: "Show full Nebula transcript" });
    expect(callerToggle).toHaveAttribute("aria-expanded", "false");
    expect(assistantToggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText(/Please check the active goal now/)).toBeVisible();
    expect(screen.getByText(/I am checking the active goal/)).toBeVisible();
    expect(screen.queryByText(/^First part of an extended request/)).not.toBeInTheDocument();
    await user.click(callerToggle);
    expect(screen.getByText(/^First part of an extended request/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Collapse your transcript" })).toHaveAttribute("aria-expanded", "true");
    expect(assistantToggle).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByRole("button", { name: "Collapse your transcript" }));
    expect(screen.queryByText(/^First part of an extended request/)).not.toBeInTheDocument();
    expect(screen.getByText("Speaking")).toBeVisible();
    await act(async () => FakePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 1900, delegation: { id: "delegation_1", target: "client" } }));
    const workStatus = await screen.findByText(/^Checking:/, {}, { timeout: 3000 });
    expect(onDelegate).toHaveBeenCalledWith(caller);
    expect(workStatus.compareDocumentPosition(screen.getByLabelText("Voice transcript")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await act(async () => finishDelegation("Checked the goal."));
  });

  it("binds the remote audio track and starts playback independently of captions", async () => {
    const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    class FakeRemoteMediaStream {
      constructor(public tracks: MediaStreamTrack[]) {}
      getTracks() { return this.tracks; }
    }
    vi.stubGlobal("MediaStream", FakeRemoteMediaStream);
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(microphone)} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    const remote = { kind: "audio" } as MediaStreamTrack;
    await act(async () => FakePeer.latest.dispatchEvent(Object.assign(new Event("track"), { track: remote })));
    const output = document.querySelector("audio") as HTMLAudioElement;
    expect((output.srcObject as unknown as FakeRemoteMediaStream).getTracks()).toEqual([remote]);
    expect(output.muted).toBe(false);
    expect(output.volume).toBe(1);
    expect(play).toHaveBeenCalledOnce();
  });

  it("shows the active microphone and switches to a selected input", async () => {
    const user = userEvent.setup();
    const currentTrack = { enabled: true, label: "iPhone Microphone", stop: vi.fn() };
    const chosenTrack = { enabled: true, label: "MacBook Pro Microphone", stop: vi.fn() };
    const current = { getTracks: () => [currentTrack], getAudioTracks: () => [currentTrack] } as unknown as MediaStream;
    const chosen = { getTracks: () => [chosenTrack], getAudioTracks: () => [chosenTrack] } as unknown as MediaStream;
    const getUserMedia = vi.fn().mockResolvedValue(chosen);
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: {
      getUserMedia,
      enumerateDevices: vi.fn().mockResolvedValue([
        { kind: "audioinput", deviceId: "iphone", label: "iPhone Microphone" },
        { kind: "audioinput", deviceId: "mac", label: "MacBook Pro Microphone" },
      ]),
    } });
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(current)} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    await user.click(screen.getByRole("button", { name: "Microphone input" }));
    expect(screen.getByRole("group", { name: "Microphone input" })).toHaveTextContent("Using iPhone Microphone");
    await user.selectOptions(screen.getByRole("combobox", { name: "Input device" }), "mac");
    expect(currentTrack.enabled).toBe(false);
    expect(FakePeer.latest.channel.sent).toEqual(expect.arrayContaining([expect.objectContaining({ type: "session.close" })]));
    await act(async () => FakePeer.latest.channel.emit({ type: "session.closed" }));
    await user.click(screen.getByRole("button", { name: "Resume Voice" }));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledWith({ audio: {
      echoCancellation: true, noiseSuppression: true, deviceId: { exact: "mac" },
    } }));
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledTimes(2));
    expect(currentTrack.stop).toHaveBeenCalledOnce();
    expect(screen.getByRole("group", { name: "Microphone input" })).toHaveTextContent("Using MacBook Pro Microphone");
  });

  it("moves the orb with microphone energy and settles it when muted", async () => {
    const track = { enabled: true, stop: vi.fn() };
    const liveMicrophone = { getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream;
    class FakeAudioContext {
      createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() }; }
      createAnalyser() { return { fftSize: 512, connect: vi.fn(), disconnect: vi.fn(), getByteTimeDomainData: (samples: Uint8Array) => samples.fill(180) }; }
      createGain() { return { gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }; }
      destination = {};
      resume() { return Promise.resolve(); }
      close() { return Promise.resolve(); }
    }
    vi.stubGlobal("AudioContext", FakeAudioContext);
    let frame: FrameRequestCallback | undefined;
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => { frame = callback; return 1; });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
    const api = {
      startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live_1", sdp: "answer" }),
      getVoiceWorkRoster: vi.fn().mockResolvedValue(roster),
    } as unknown as ApiClient;
    render(<NebulaVoice api={api} project={{ id: "project", name: "Project" }} initialMicrophone={Promise.resolve(liveMicrophone)} onDelegate={vi.fn()} onExit={vi.fn()} />);
    await waitFor(() => expect(api.startVoiceSession).toHaveBeenCalledOnce());
    await act(async () => { frame?.(0); frame?.(16); });
    const orb = screen.getByTestId("voice-orb");
    const moving = Number(orb.style.getPropertyValue("--voice-scale"));
    expect(moving).toBeGreaterThan(1.02);
    expect(Number.parseFloat(orb.style.getPropertyValue("--voice-rise"))).toBeLessThan(-1);
    await userEvent.click(screen.getByRole("button", { name: "Turn microphone off" }));
    await act(async () => { for (let index = 0; index < 10; index += 1) frame?.(32 + index * 16); });
    expect(Number(orb.style.getPropertyValue("--voice-scale"))).toBeLessThan(moving);
    expect(Number.parseFloat(orb.style.getPropertyValue("--voice-rise"))).toBeGreaterThan(-1);
  });
});
