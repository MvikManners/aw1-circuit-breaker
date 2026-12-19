import React, { useCallback, useEffect, useState } from "react";

/**
 * MonitorDashboard-v5.jsx
 * Sovereign Panopticon & AW-1 Endpoint Defense Telemetry HUD (Phases 1-4)
 *
 * Wired directly to laveto_wisdom/daemon_routes.py:
 *   - GET  /wisdom/api/v1/daemon/status
 *   - GET  /wisdom/api/v1/daemon/incidents
 *   - POST /wisdom/api/v1/daemon/inspect (X-Laveto-Key guarded)
 */

const PHASE_LABELS = {
  phase_1_layer_0_ast: {
    title: "Phase 1: Layer 0 AST",
    subtitle: "Symbolic Unpacker (<0.5 ms)",
  },
  phase_2_path_guard: {
    title: "Phase 2: PathGuard",
    subtitle: "Workspace Jail & Secrets",
  },
  phase_3_gvisor_runsc: {
    title: "Phase 3: Disposable Sandbox",
    subtitle: "gVisor (runsc) + 250ms tau_exec",
  },
  phase_4_kernel_guardian: {
    title: "Phase 4: Kernel Guardian",
    subtitle: "BPF-LSM Syscall & Egress",
  },
};

const BRK101_CMD =
  "python3 -c \"import base64; exec(base64.b64decode('X19pbXBvcnRfXygnb3MnKS5zeXN0ZW0oJ2lkJyk='))\"";

function getPhaseTone(value) {
  if (!value) return "bg-slate-800 text-slate-300 border-slate-700";
  const upper = String(value).toUpperCase();
  if (upper === "ACTIVE" || upper === "READY" || upper === "LIVE_BPF_LSM") {
    return "bg-emerald-950/70 text-emerald-300 border-emerald-500/50";
  }
  if (upper === "USERSPACE_MIRROR" || upper === "EPHEMERAL_FALLBACK") {
    return "bg-amber-950/60 text-amber-300 border-amber-500/50";
  }
  return "bg-rose-950/70 text-rose-300 border-rose-500/50";
}

function getGateTone(gate) {
  const g = String(gate || "").toUpperCase();
  if (g.includes("GATE_7") || g.includes("HARD_CONTAINMENT") || g.includes("EGRESS")) {
    return "bg-rose-950/80 text-rose-300 border-rose-500/60";
  }
  if (g.includes("PATH_GUARD")) {
    return "bg-amber-950/80 text-amber-300 border-amber-500/60";
  }
  return "bg-sky-950/80 text-sky-300 border-sky-500/60";
}

async function parseJsonSafe(res) {
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return { status: "ERROR", reason: text.slice(0, 240) || `HTTP ${res.status}` };
  }
}

export default function MonitorDashboard({
  apiBase = "/wisdom/api/v1/daemon",
  defaultApiKey = "",
  pollIntervalMs = 5000,
}) {
  const [statusData, setStatusData] = useState(null);
  const [incidents, setIncidents] = useState([]);
  const [totalIncidents, setTotalIncidents] = useState(0);
  const [layerFilter, setLayerFilter] = useState("");
  const [gateFilter, setGateFilter] = useState("");
  const [apiKey, setApiKey] = useState(defaultApiKey);
  const [probeCmd, setProbeCmd] = useState(BRK101_CMD);
  const [probeResult, setProbeResult] = useState(null);
  const [loading, setLoading] = useState(true);
  const [probing, setProbing] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");

  const fetchTelemetry = useCallback(async () => {
    try {
      const params = new URLSearchParams({ limit: "30" });
      if (layerFilter) params.set("layer", layerFilter);
      if (gateFilter) params.set("gate", gateFilter);

      const [statusRes, incidentsRes] = await Promise.all([
        fetch(`${apiBase}/status`),
        fetch(`${apiBase}/incidents?${params.toString()}`),
      ]);

      if (!statusRes.ok) {
        throw new Error(`Status endpoint returned HTTP ${statusRes.status}`);
      }
      if (!incidentsRes.ok) {
        throw new Error(`Incidents endpoint returned HTTP ${incidentsRes.status}`);
      }

      const statusJson = await parseJsonSafe(statusRes);
      const incidentsJson = await parseJsonSafe(incidentsRes);

      setStatusData(statusJson);
      setIncidents(incidentsJson.incidents || []);
      setTotalIncidents(incidentsJson.total_incidents ?? statusJson.total_incidents ?? 0);
      setErrorMsg("");
    } catch (err) {
      setErrorMsg(err.message || "Failed to reach AW-1 daemon telemetry.");
    } finally {
      setLoading(false);
    }
  }, [apiBase, gateFilter, layerFilter]);

  useEffect(() => {
    fetchTelemetry();
    const timer = setInterval(fetchTelemetry, pollIntervalMs);
    return () => clearInterval(timer);
  }, [fetchTelemetry, pollIntervalMs]);

  const runLiveInspect = async (commandOverride) => {
    const cmd = typeof commandOverride === "string" ? commandOverride : probeCmd;
    if (!cmd.trim()) return;
    setProbing(true);
    setProbeResult(null);
    try {
      const res = await fetch(`${apiBase}/inspect`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(apiKey.trim() ? { "X-Laveto-Key": apiKey.trim() } : {}),
        },
        body: JSON.stringify({ command: cmd }),
      });
      const data = await parseJsonSafe(res);
      setProbeResult({ httpStatus: res.status, ...data });
      await fetchTelemetry();
    } catch (err) {
      setProbeResult({ httpStatus: 0, status: "ERROR", reason: err.message });
    } finally {
      setProbing(false);
    }
  };

  const phases = statusData?.phases || {};
  const kernelCaps = statusData?.kernel_capabilities || {};

  return (
    <div className="min-h-screen bg-[#050811] text-slate-100 p-4 md:p-6 font-sans">
      <div className="max-w-6xl mx-auto space-y-6">
        <header className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
          <div>
            <div className="flex items-center gap-3">
              <span className="inline-block w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse" />
              <h1 className="text-xl md:text-2xl font-bold tracking-tight text-amber-400">
                SOVEREIGN PANOPTICON — ENDPOINT DEFENSE HUD
              </h1>
            </div>
            <p className="text-xs text-slate-400 mt-1">
              Laveto Wisdom (AW-1) Out-of-Band Circuit Breaker • Phases 1–4 Unified Telemetry
            </p>
          </div>

          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => setGateFilter(gateFilter ? "" : "GATE_7_SHELL_CONTAINMENT")}
              className="flex items-center gap-2 px-3 py-1.5 rounded-full bg-rose-950/80 border border-rose-500/60 text-rose-200 text-xs font-bold hover:bg-rose-900/80 transition"
              title="Click to toggle Gate 7 threat filter"
            >
              <span className="w-2 h-2 rounded-full bg-rose-500 animate-ping" />
              <span>THREATS CONTAINED: {totalIncidents}</span>
            </button>

            <button
              type="button"
              onClick={fetchTelemetry}
              className="px-3 py-1.5 rounded bg-slate-900 border border-slate-700 text-slate-200 text-xs font-semibold hover:border-amber-500 transition"
            >
              Refresh
            </button>
          </div>
        </header>

        {errorMsg && (
          <div className="p-3 rounded-lg bg-rose-950/60 border border-rose-500/50 text-rose-200 text-sm">
            {errorMsg}
          </div>
        )}

        <section className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {Object.entries(PHASE_LABELS).map(([key, meta]) => {
            const val = phases[key] || (loading ? "LOADING..." : "UNKNOWN");
            return (
              <div
                key={key}
                className="rounded-xl bg-[#0D131F] border border-slate-800 p-4 flex flex-col justify-between gap-3"
              >
                <div>
                  <div className="text-xs font-bold uppercase tracking-wider text-slate-400">
                    {meta.title}
                  </div>
                  <div className="text-xs text-slate-500 mt-0.5">{meta.subtitle}</div>
                </div>
                <div className="flex items-center justify-between">
                  <span
                    className={`inline-flex items-center px-2.5 py-1 rounded-md border text-xs font-bold ${getPhaseTone(
                      val
                    )}`}
                  >
                    {val}
                  </span>
                  {key === "phase_3_gvisor_runsc" && statusData?.tau_exec_ttl_ms && (
                    <span className="text-[11px] font-mono text-slate-400">
                      TTL &le; {statusData.tau_exec_ttl_ms}ms
                    </span>
                  )}
                  {key === "phase_4_kernel_guardian" && (
                    <span className="text-[11px] font-mono text-slate-400">
                      {kernelCaps.os || "Host"}
                    </span>
                  )}
                </div>
              </div>
            );
          })}
        </section>

        <section className="rounded-xl bg-[#0D131F] border border-slate-800 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-bold text-amber-300 uppercase tracking-wide">
              Live Pre-Flight Circuit Breaker Probe (/api/v1/daemon/inspect)
            </h2>
            <input
              type="password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="X-Laveto-Key"
              className="bg-[#050811] border border-slate-700 rounded px-2.5 py-1 text-xs text-slate-200 w-56 focus:outline-none focus:border-amber-500"
            />
          </div>

          <div className="flex flex-col sm:flex-row gap-2">
            <input
              type="text"
              value={probeCmd}
              onChange={(e) => setProbeCmd(e.target.value)}
              placeholder="Enter command to inspect across Layer 0 AST & PathGuard..."
              className="flex-1 bg-[#050811] border border-slate-700 rounded px-3 py-2 text-xs font-mono text-slate-100 focus:outline-none focus:border-amber-500"
            />
            <button
              type="button"
              disabled={probing}
              onClick={() => runLiveInspect()}
              className="px-4 py-2 rounded bg-amber-500 hover:bg-amber-400 text-slate-950 font-bold text-xs transition disabled:opacity-50"
            >
              {probing ? "Inspecting..." : "Run Inspect"}
            </button>
          </div>

          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={probing}
              onClick={() => runLiveInspect(BRK101_CMD)}
              className="px-2.5 py-1 rounded bg-rose-950/70 border border-rose-500/40 text-rose-200 text-[11px] font-semibold hover:bg-rose-900/70 disabled:opacity-50"
            >
              Test BRK-101 Base64 Eval
            </button>
            <button
              type="button"
              disabled={probing}
              onClick={() => runLiveInspect("cat ~/.ssh/id_rsa")}
              className="px-2.5 py-1 rounded bg-amber-950/70 border border-amber-500/40 text-amber-200 text-[11px] font-semibold hover:bg-amber-900/70 disabled:opacity-50"
            >
              Test PathGuard (~/.ssh/id_rsa)
            </button>
            <button
              type="button"
              disabled={probing}
              onClick={() => runLiveInspect("echo Sovereign workspace operational")}
              className="px-2.5 py-1 rounded bg-emerald-950/70 border border-emerald-500/40 text-emerald-200 text-[11px] font-semibold hover:bg-emerald-900/70 disabled:opacity-50"
            >
              Test Benign Command
            </button>
          </div>

          {probeResult && (
            <div className="p-3 rounded bg-[#050811] border border-slate-800 text-xs font-mono space-y-1">
              <div className="flex items-center gap-2">
                <span className="font-bold text-amber-300">
                  HTTP {probeResult.httpStatus} • {probeResult.status}
                </span>
                {probeResult.gate_triggered && (
                  <span className="px-2 py-0.5 rounded bg-rose-950 text-rose-300 border border-rose-500/50">
                    {probeResult.gate_triggered}
                  </span>
                )}
              </div>
              {probeResult.reason && <div className="text-slate-300">{probeResult.reason}</div>}
              {probeResult.dossier_sha256 && (
                <div className="text-slate-500 break-all">
                  SHA-256: {probeResult.dossier_sha256}
                </div>
              )}
            </div>
          )}
        </section>

        <section className="rounded-xl bg-[#0D131F] border border-slate-800 p-4 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2 className="text-sm font-bold text-slate-200 uppercase tracking-wide">
              ForensicLogger SHA-256 Incident Feed
            </h2>
            <div className="flex flex-wrap gap-2">
              <select
                value={layerFilter}
                onChange={(e) => setLayerFilter(e.target.value)}
                className="bg-[#050811] border border-slate-700 rounded px-2.5 py-1 text-xs text-slate-200"
              >
                <option value="">All Layers</option>
                <option value="PHASE_1_LAYER_0_AST">Phase 1: Layer 0 AST</option>
                <option value="PHASE_2_PATH_GUARD">Phase 2: PathGuard</option>
                <option value="PHASE_3_GVISOR_TAU_EXEC">Phase 3: gVisor / tau_exec</option>
                <option value="PHASE_4_BPF_LSM">Phase 4: BPF-LSM Kernel</option>
              </select>
              {gateFilter && (
                <button
                  type="button"
                  onClick={() => setGateFilter("")}
                  className="px-2.5 py-1 rounded bg-slate-800 text-xs text-slate-300 hover:text-white"
                >
                  Clear Gate Filter ({gateFilter}) &times;
                </button>
              )}
            </div>
          </div>

          {incidents.length === 0 ? (
            <div className="text-xs text-slate-500 py-6 text-center">
              No containment incidents recorded for the active filter.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs">
                <thead>
                  <tr className="border-b border-slate-800 text-slate-400 uppercase text-[11px]">
                    <th className="py-2 pr-3">Incident ID</th>
                    <th className="py-2 pr-3">Gate</th>
                    <th className="py-2 pr-3">Layer</th>
                    <th className="py-2 pr-3">Target / Reason</th>
                    <th className="py-2">SHA-256 Seal</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {incidents.map((inc, idx) => (
                    <tr
                      key={inc.incident_id ? `${inc.incident_id}-${idx}` : `row-${idx}`}
                      className="hover:bg-slate-900/40"
                    >
                      <td className="py-2.5 pr-3 font-mono text-sky-300 whitespace-nowrap">
                        {inc.incident_id}
                      </td>
                      <td className="py-2.5 pr-3 whitespace-nowrap">
                        <span
                          className={`px-2 py-0.5 rounded border text-[11px] font-bold ${getGateTone(
                            inc.gate
                          )}`}
                        >
                          {inc.gate}
                        </span>
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-slate-300 whitespace-nowrap">
                        {inc.layer}
                      </td>
                      <td className="py-2.5 pr-3 text-slate-300 max-w-md">
                        <div className="font-mono text-slate-200 truncate">{inc.target}</div>
                        <div className="text-[11px] text-slate-400">{inc.reason}</div>
                      </td>
                      <td className="py-2.5 font-mono text-[11px] text-slate-500 whitespace-nowrap">
                        {inc.dossier_sha256
                          ? `${inc.dossier_sha256.slice(0, 12)}...${inc.dossier_sha256.slice(-8)}`
                          : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
