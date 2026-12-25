/**
 * JSON that keeps the digits a producer published.
 *
 * `JSON.parse` turns every number into a double, so 9007199254740993 comes back
 * as 9007199254740992 and 1.0 as 1. Published results promise the exact value,
 * so a number a double would print differently is kept as its original text.
 * Every other number stays an ordinary number.
 */

export class ExactNumber {
  constructor(readonly text: string) {}
  toString(): string { return this.text; }
  valueOf(): number { return Number(this.text); }
  toJSON(): number { return Number(this.text); }
}

export function isNumeric(value: unknown): value is number | ExactNumber {
  return typeof value === "number" || value instanceof ExactNumber;
}

const INTEGER = /^-?\d+$/;

/** Order two numbers, telling apart integers that share a nearest double. */
export function compareNumeric(left: number | ExactNumber, right: number | ExactNumber): number {
  const [a, b] = [Number(left), Number(right)];
  if (a !== b) return a < b ? -1 : 1;
  const [leftText, rightText] = [String(left), String(right)];
  if (leftText === rightText || !INTEGER.test(leftText) || !INTEGER.test(rightText)) return 0;
  const [exactLeft, exactRight] = [BigInt(leftText), BigInt(rightText)];
  return exactLeft === exactRight ? 0 : exactLeft < exactRight ? -1 : 1;
}

// Stands in for an exact number while the text passes through JSON.parse or
// JSON.stringify. It is random per page, so no published string can match it.
const MARK = `exact-number-${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}:`;
const TOKEN = /"[^"\\]*(?:\\.[^"\\]*)*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
const MARKED = new RegExp(`"${MARK}([^"]+)"`, "g");

export function parseExactJson(text: string): unknown {
  let marked = false;
  const source = text.replace(TOKEN, (token) => {
    if (token[0] === '"' || String(Number(token)) === token) return token;
    marked = true;
    return `"${MARK}${token}"`;
  });
  if (!marked) return JSON.parse(text);
  return JSON.parse(source, (_key, value: unknown) =>
    typeof value === "string" && value.startsWith(MARK) ? new ExactNumber(value.slice(MARK.length)) : value);
}

export function stringifyExactJson(value: unknown): string | undefined {
  let marked = false;
  const text = JSON.stringify(value, function (this: Record<string, unknown>, key: string, item: unknown) {
    const original = this[key];
    if (!(original instanceof ExactNumber)) return item;
    marked = true;
    return MARK + original.text;
  }, 2) as string | undefined;
  return marked ? text?.replace(MARKED, "$1") : text;
}
