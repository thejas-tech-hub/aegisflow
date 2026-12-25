import { useCallback, useEffect, useRef, useState } from "react";
import { API_BASE_URL, WS_CORRIDOR_URL } from "../config";
import type {
  ABFrameSnapshot,
  BenchmarkSummary,
  ChartHistoryPoint,
  ControlMode,
  JunctionID,
  ScenarioPreset,
  ShieldEventEntry,
  SimControlRequest,
  SimControlResponse,
  SocketConnectionStatus,
  SpeedMultiplier,
} from "../types/telemetry";

const MAX_CHART_HISTORY = 120;
const MAX_SHIELD_EVENTS = 100;
const RECONNECT_BACKOFF_MS: readonly number[] = [2000, 4000, 6000];
const HEARTBEAT_INTERVAL_MS = 25000;
const CLOUD_WAKEUP_NOTICE_MS = 5000;
const JUNCTIONS: readonly JunctionID[] = ["J_A", "J_B", "J_C"];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isABFrameSnapshot(value: unknown): value is ABFrameSnapshot {
  if (!isRecord(value)) {
    return false;
  }
  return (
    typeof value.tick === "number" &&
    typeof value.scenario === "string" &&
    isRecord(value.baseline) &&
    isRecord(value.aegisflow) &&
    isRecord(value.comparison_kpis)
  );
}

export interface UseCorridorSocketResult {
  latestFrame: ABFrameSnapshot | null;
  chartHistory: ChartHistoryPoint[];
  shieldEvents: ShieldEventEntry[];
  connectionStatus: SocketConnectionStatus;
  isSlowConnecting: boolean;
  isRunning: boolean;
  aiFaultActive: boolean;
  controlMode: ControlMode;
  scenario: ScenarioPreset;
  speedMultiplier: SpeedMultiplier;
  evInjectedAtJa: boolean;
  actionError: string | null;
  start: () => Promise<void>;
  pause: () => Promise<void>;
  reset: () => Promise<void>;
  step: () => Promise<void>;
  setScenario: (nextScenario: ScenarioPreset) => Promise<void>;
  setSpeed: (nextSpeed: SpeedMultiplier) => Promise<void>;
  injectEv: () => Promise<void>;
  toggleFault: () => Promise<void>;
  runBenchmark: (targetScenario?: ScenarioPreset) => Promise<BenchmarkSummary>;
}

export function useCorridorSocket(): UseCorridorSocketResult {
  const [latestFrame, setLatestFrame] = useState<ABFrameSnapshot | null>(null);
  const [chartHistory, setChartHistory] = useState<ChartHistoryPoint[]>([]);
  const [shieldEvents, setShieldEvents] = useState<ShieldEventEntry[]>([]);
  const [connectionStatus, setConnectionStatus] =
    useState<SocketConnectionStatus>("reconnecting");
  const [isSlowConnecting, setIsSlowConnecting] = useState<boolean>(false);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [aiFaultActive, setAiFaultActive] = useState<boolean>(false);
  const [controlMode, setControlMode] = useState<ControlMode>(
    "AEGISFLOW_AUTONOMOUS"
  );
  const [scenario, setScenarioState] =
    useState<ScenarioPreset>("peak_spillback");
  const [speedMultiplier, setSpeedMultiplier] = useState<SpeedMultiplier>(1);
  const [evInjectedAtJa, setEvInjectedAtJa] = useState<boolean>(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const lastPhasesRef = useRef<Partial<Record<JunctionID, string>>>({});
  const pendingStepRef = useRef<boolean>(false);
  const restoreSpeedRef = useRef<SpeedMultiplier | null>(null);

  const postSimControl = useCallback(
    async (payload: SimControlRequest): Promise<SimControlResponse> => {
      const response = await fetch(`${API_BASE_URL}/api/v1/sim/control`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        const text = await response.text();
        throw new Error(`Control HTTP ${response.status}: ${text}`);
      }
      const data: unknown = await response.json();
      if (!isRecord(data) || typeof data.is_running !== "boolean") {
        throw new Error("Invalid SimControlResponse payload from gateway");
      }
      const typed = data as unknown as SimControlResponse;
      setIsRunning(typed.is_running);
      setAiFaultActive(Boolean(typed.ai_fault_active));
      setControlMode(typed.control_mode ?? "AEGISFLOW_AUTONOMOUS");
      setScenarioState(typed.scenario);
      setSpeedMultiplier(typed.speed_multiplier);
      setEvInjectedAtJa(typed.ev_injected_at_ja);
      setActionError(null);
      return typed;
    },
    []
  );

  const pause = useCallback(async (): Promise<void> => {
    try {
      await postSimControl({ action: "pause" });
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to pause simulation"
      );
    }
  }, [postSimControl]);

  const setSpeed = useCallback(
    async (nextSpeed: SpeedMultiplier): Promise<void> => {
      try {
        await postSimControl({
          action: "set_speed",
          speed_multiplier: nextSpeed,
        });
      } catch (err: unknown) {
        setActionError(
          err instanceof Error ? err.message : "Failed to update speed"
        );
      }
    },
    [postSimControl]
  );

  const processFrame = useCallback(
    (frame: ABFrameSnapshot): void => {
      setLatestFrame(frame);
      setScenarioState(frame.scenario);
      if (typeof frame.ai_fault_active === "boolean") {
        setAiFaultActive(frame.ai_fault_active);
      }
      if (frame.control_mode) {
        setControlMode(frame.control_mode);
      }

      if (typeof frame.is_running === "boolean") {
        setIsRunning(frame.is_running);
      } else if (
        frame.baseline.kpis.ev_completed &&
        frame.aegisflow.kpis.ev_completed
      ) {
        setIsRunning(false);
      }

      const nextPoint: ChartHistoryPoint = {
        tick: frame.tick,
        baselineJbQueueM: frame.baseline.states.J_B.queue_length_m,
        aegisflowJbQueueM: frame.aegisflow.states.J_B.queue_length_m,
        baselinePeakQueueM: frame.baseline.kpis.peak_queue_length_m,
        aegisflowPeakQueueM: frame.aegisflow.kpis.peak_queue_length_m,
      };

      setChartHistory((prev) => {
        if (frame.tick === 0) {
          return [nextPoint];
        }
        const withoutDup = prev.filter((pt) => pt.tick !== frame.tick);
        return [...withoutDup, nextPoint].slice(-MAX_CHART_HISTORY);
      });

      const newEvents: ShieldEventEntry[] = [];
      for (const jid of JUNCTIONS) {
        const cmd = frame.aegisflow.commands[jid];
        const prevPhase = lastPhasesRef.current[jid];
        const phaseChanged =
          prevPhase !== undefined && prevPhase !== cmd.approved_phase;
        lastPhasesRef.current[jid] = cmd.approved_phase;

        const isWatchdog =
          cmd.audit_message.includes("WATCHDOG_FALLBACK") ||
          cmd.audit_message.includes("WATCHDOG_RESTORE");
        const isNotable =
          isWatchdog ||
          cmd.shield_decision !== "APPROVED" ||
          phaseChanged ||
          frame.tick === 0 ||
          cmd.original_action_type !== "HOLD";

        if (isNotable) {
          const idTag = cmd.audit_message.includes("WATCHDOG_FALLBACK")
            ? "wf"
            : cmd.audit_message.includes("WATCHDOG_RESTORE")
              ? "wr"
              : "cmd";
          newEvents.push({
            id: `${frame.tick}-${jid}-${cmd.timestamp}-${idTag}`,
            tick: frame.tick,
            timestamp: cmd.timestamp,
            junctionId: jid,
            decision: cmd.shield_decision,
            originalAction: cmd.original_action_type,
            approvedPhase: cmd.approved_phase,
            approvedDurationS: cmd.approved_duration_s,
            violatedInvariants: cmd.violated_invariants,
            auditMessage: cmd.audit_message,
          });
        }
      }

      if (frame.tick === 0) {
        setShieldEvents(newEvents.reverse());
      } else if (newEvents.length > 0) {
        setShieldEvents((prev) => {
          const existingIds = new Set(prev.map((item) => item.id));
          const uniqueIncoming = newEvents
            .filter((item) => !existingIds.has(item.id))
            .reverse();
          return [...uniqueIncoming, ...prev].slice(0, MAX_SHIELD_EVENTS);
        });
      }

      if (pendingStepRef.current) {
        pendingStepRef.current = false;
        const restore = restoreSpeedRef.current;
        restoreSpeedRef.current = null;
        void (async () => {
          await pause();
          if (restore !== null && restore !== 4) {
            await setSpeed(restore);
          }
        })();
      }
    },
    [pause, setSpeed]
  );

  useEffect(() => {
    let ws: WebSocket | null = null;
    let reconnectTimer: number | null = null;
    let heartbeatTimer: number | null = null;
    let slowConnectTimer: number | null = null;
    let unmounted = false;
    let retryAttempt = 0;
    let awaitingPong = false;
    let slowNoticeShown = false;

    function clearHeartbeat(): void {
      if (heartbeatTimer !== null) {
        window.clearInterval(heartbeatTimer);
        heartbeatTimer = null;
      }
      awaitingPong = false;
    }

    function startSlowConnectTimer(): void {
      if (slowNoticeShown || slowConnectTimer !== null || unmounted) {
        return;
      }
      slowConnectTimer = window.setTimeout(() => {
        slowConnectTimer = null;
        slowNoticeShown = true;
        if (!unmounted) {
          setIsSlowConnecting(true);
        }
      }, CLOUD_WAKEUP_NOTICE_MS);
    }

    function clearSlowConnectTimer(): void {
      if (slowConnectTimer !== null) {
        window.clearTimeout(slowConnectTimer);
        slowConnectTimer = null;
      }
      slowNoticeShown = false;
      if (!unmounted) {
        setIsSlowConnecting(false);
      }
    }

    function scheduleReconnect(): void {
      if (unmounted || reconnectTimer !== null) {
        return;
      }
      const delayMs =
        RECONNECT_BACKOFF_MS[
          Math.min(retryAttempt, RECONNECT_BACKOFF_MS.length - 1)
        ];
      retryAttempt = Math.min(retryAttempt + 1, RECONNECT_BACKOFF_MS.length - 1);
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = null;
        connect();
      }, delayMs);
    }

    function connect(): void {
      if (unmounted) {
        return;
      }
      setConnectionStatus((prev) =>
        prev === "connected" ? "connected" : "reconnecting"
      );
      startSlowConnectTimer();

      const socket = new WebSocket(WS_CORRIDOR_URL);
      ws = socket;

      socket.onopen = () => {
        if (unmounted || ws !== socket) {
          return;
        }
        retryAttempt = 0;
        clearSlowConnectTimer();
        setConnectionStatus("connected");
        setActionError(null);

        clearHeartbeat();
        heartbeatTimer = window.setInterval(() => {
          if (
            unmounted ||
            ws !== socket ||
            socket.readyState !== WebSocket.OPEN
          ) {
            return;
          }
          if (awaitingPong) {
            socket.close();
            return;
          }
          awaitingPong = true;
          try {
            socket.send(JSON.stringify({ type: "ping" }));
          } catch {
            socket.close();
          }
        }, HEARTBEAT_INTERVAL_MS);
      };

      socket.onmessage = (event: MessageEvent<string>) => {
        if (unmounted || ws !== socket) {
          return;
        }
        awaitingPong = false;
        try {
          const parsed: unknown = JSON.parse(event.data);
          if (isRecord(parsed) && parsed.type === "pong") {
            return;
          }
          if (isRecord(parsed) && parsed.type === "ping") {
            if (socket.readyState === WebSocket.OPEN) {
              socket.send(JSON.stringify({ type: "pong" }));
            }
            return;
          }
          if (isABFrameSnapshot(parsed)) {
            processFrame(parsed);
          }
        } catch {
          // Ignore malformed non-JSON messages.
        }
      };

      socket.onerror = () => {
        if (!unmounted && ws === socket) {
          setConnectionStatus("reconnecting");
        }
      };

      socket.onclose = () => {
        if (ws === socket) {
          clearHeartbeat();
        }
        if (unmounted || ws !== socket) {
          return;
        }
        setConnectionStatus("reconnecting");
        startSlowConnectTimer();
        scheduleReconnect();
      };
    }

    connect();

    return () => {
      unmounted = true;
      clearHeartbeat();
      if (slowConnectTimer !== null) {
        window.clearTimeout(slowConnectTimer);
      }
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
      }
      if (ws !== null) {
        ws.close();
        ws = null;
      }
    };
  }, [processFrame]);

  const start = useCallback(async (): Promise<void> => {
    try {
      await postSimControl({
        action: "start",
        scenario,
        speed_multiplier: speedMultiplier,
      });
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to start simulation"
      );
    }
  }, [postSimControl, scenario, speedMultiplier]);

  const reset = useCallback(async (): Promise<void> => {
    try {
      pendingStepRef.current = false;
      lastPhasesRef.current = {};
      setChartHistory([]);
      setShieldEvents([]);
      await postSimControl({ action: "reset", scenario });
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to reset simulation"
      );
    }
  }, [postSimControl, scenario]);

  const step = useCallback(async (): Promise<void> => {
    try {
      restoreSpeedRef.current = speedMultiplier;
      pendingStepRef.current = true;
      await postSimControl({
        action: "start",
        scenario,
        speed_multiplier: 4,
      });
    } catch (err: unknown) {
      pendingStepRef.current = false;
      restoreSpeedRef.current = null;
      setActionError(
        err instanceof Error ? err.message : "Failed to step simulation"
      );
    }
  }, [postSimControl, scenario, speedMultiplier]);

  const setScenario = useCallback(
    async (nextScenario: ScenarioPreset): Promise<void> => {
      try {
        pendingStepRef.current = false;
        lastPhasesRef.current = {};
        setChartHistory([]);
        setShieldEvents([]);
        await postSimControl({
          action: "set_scenario",
          scenario: nextScenario,
        });
      } catch (err: unknown) {
        setActionError(
          err instanceof Error ? err.message : "Failed to switch scenario"
        );
      }
    },
    [postSimControl]
  );

  const injectEv = useCallback(async (): Promise<void> => {
    try {
      await postSimControl({ action: "inject_ev" });
      if (!isRunning) {
        await postSimControl({
          action: "start",
          scenario,
          speed_multiplier: speedMultiplier,
        });
      }
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to dispatch EV"
      );
    }
  }, [isRunning, postSimControl, scenario, speedMultiplier]);

  const toggleFault = useCallback(async (): Promise<void> => {
    try {
      await postSimControl({ action: "toggle_fault" });
    } catch (err: unknown) {
      setActionError(
        err instanceof Error ? err.message : "Failed to toggle AI fault mode"
      );
    }
  }, [postSimControl]);

  const runBenchmark = useCallback(
    async (targetScenario?: ScenarioPreset): Promise<BenchmarkSummary> => {
      const activeScenario = targetScenario ?? scenario;
      const response = await fetch(
        `${API_BASE_URL}/api/v1/sim/benchmark?scenario=${encodeURIComponent(activeScenario)}&seed=42&max_ticks=150`,
        { method: "GET" }
      );
      if (!response.ok) {
        throw new Error(`Benchmark HTTP ${response.status}`);
      }
      const data: unknown = await response.json();
      if (!isRecord(data) || !isRecord(data.comparison_kpis)) {
        throw new Error("Invalid BenchmarkSummary payload");
      }
      return data as unknown as BenchmarkSummary;
    },
    [scenario]
  );

  return {
    latestFrame,
    chartHistory,
    shieldEvents,
    connectionStatus,
    isSlowConnecting,
    isRunning,
    aiFaultActive,
    controlMode,
    scenario,
    speedMultiplier,
    evInjectedAtJa,
    actionError,
    start,
    pause,
    reset,
    step,
    setScenario,
    setSpeed,
    injectEv,
    toggleFault,
    runBenchmark,
  };
}
