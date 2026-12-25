import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { logCaughtDiagnostic } from "../diagnostics";

function pairingFromFragment() {
  const fragment = new URLSearchParams(window.location.hash.slice(1));
  const secret = fragment.get("pair");
  return secret ? {secret, code: fragment.get("code") ?? ""} : undefined;
}

async function refusal(response: Response): Promise<string> {
  const detail: unknown = (await response.json().catch(() => {
    // diagnostic-expected: a proxy or stopped Core can answer without JSON; the caller records the refusal.
    return undefined;
  }))?.detail;
  if (typeof detail === "string" && detail) return detail;
  // A validation failure lists its fields instead of one message.
  if (response.status === 422) return "The pairing link is incomplete, or the code or device name is not valid. Check them, or create a new pairing link.";
  return "Pairing was rejected.";
}

export function PairingGate({ children }: { children: ReactNode }) {
  const [pairing, setPairing] = useState(pairingFromFragment);
  const [code, setCode] = useState(() => pairingFromFragment()?.code ?? "");
  const [name, setName] = useState("My phone");
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const capturePairing = () => {
      const offer = pairingFromFragment();
      if (!offer) return;
      setPairing(offer);
      setCode(offer.code);
      setError(undefined);
      setBusy(false);
      history.replaceState(history.state, "", `${window.location.pathname}${window.location.search}`);
    };
    window.addEventListener("hashchange", capturePairing);
    capturePairing();
    return () => window.removeEventListener("hashchange", capturePairing);
  }, []);
  if (!pairing) return children;

  const redeem = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(undefined);
    try {
      const response = await fetch("/api/v1/auth/pairings/redeem", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ secret: pairing.secret, confirmation_code: code, name }),
      });
      if (!response.ok) throw new Error(await refusal(response));
      window.location.replace("/");
    } catch (caught) {
      logCaughtDiagnostic("interface.device_pairing.redeem_failed", "This browser could not redeem the device pairing.", caught, "device-pairing");
      setError(caught instanceof Error ? caught.message : "Pairing failed.");
      setBusy(false);
    }
  };
  return <main className="pairing-gate"><form className="panel" onSubmit={(event) => void redeem(event)}><h1>Pair this device</h1><p>Verify the code shown by Nebula on the desktop before granting this browser access.</p><label>Confirmation code<input required inputMode="numeric" pattern="[0-9]{6}" value={code} onChange={(event) => setCode(event.target.value)} /></label><label>Device name<input required maxLength={200} value={name} onChange={(event) => setName(event.target.value)} /></label>{error && <p role="alert">{error}</p>}<button className="button primary" type="submit" disabled={busy}>{busy ? "Pairing…" : "Pair device"}</button></form></main>;
}
