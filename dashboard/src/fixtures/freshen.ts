// Fixture timestamps were captured at this instant; shifting by (now - anchor) keeps ages like "2m ago" instead of thousands of hours.
const ANCHOR_MS = Date.parse('2026-09-17T09:05:50.000Z');
const ISO = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z/g;

export function freshenTimestamps<T>(value: T): T {
  const delta = Date.now() - ANCHOR_MS;
  return JSON.parse(JSON.stringify(value).replace(ISO, (s) => new Date(Date.parse(s) + delta).toISOString()));
}
