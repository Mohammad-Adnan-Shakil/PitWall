const API_URL = (import.meta.env.VITE_API_URL || "http://localhost:8000").replace(/\/+$/, "");

const UNREACHABLE =
  "Pitwall's server did not respond. It sleeps when idle and can take about a minute to wake, so please try again shortly.";

/** Ask a question. Throws an Error whose message is safe to show the visitor. */
export async function askPitwall(question) {
  let res;
  try {
    res = await fetch(`${API_URL}/query`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
  } catch {
    throw new Error(UNREACHABLE);
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    // The API explains limits and outages in plain words, so show its message.
    throw new Error(typeof data?.detail === "string" ? data.detail : UNREACHABLE);
  }
  if (!data) throw new Error(UNREACHABLE);
  return data;
}

/** Live counts from the database, or null if the server is asleep. */
export async function getStats() {
  try {
    const res = await fetch(`${API_URL}/stats`);
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
}
