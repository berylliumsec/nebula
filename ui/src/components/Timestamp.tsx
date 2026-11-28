import { useTimestamp } from "../state/timeZonePreference";

/** A date and time in the operator's chosen zone (Settings › Appearance). Renders nothing for a missing value. */
export function Timestamp({ value, className, prefix }: { value?: string | null; className?: string; prefix?: string }) {
  const { label, title } = useTimestamp(value);
  if (!label || !value) return null;
  return <time className={className} dateTime={value} title={title}>{prefix}{label}</time>;
}
