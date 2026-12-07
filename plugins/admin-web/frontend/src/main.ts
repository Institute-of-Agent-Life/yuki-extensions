import { describe, type AdminStatus } from "./status.js";

async function show(): Promise<void> {
  const target = document.querySelector("#status");
  if (!target) return;
  const response = await fetch("api/status", { headers: { accept: "application/json" } });
  target.textContent = response.ok ? describe((await response.json()) as AdminStatus) : `status ${response.status}`;
}

void show();
