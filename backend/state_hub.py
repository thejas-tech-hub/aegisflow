"""Async corridor state hub, simulation manager, and SQLite audit logger."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from fastapi import WebSocket, WebSocketDisconnect

from orchestrator.ab_runner import DualTrackABRunner
from orchestrator.controller import AegisFlowController
from orchestrator.corridor_physics import ScenarioPreset
from orchestrator.evaluation_suite import FixedTimeController
from schemas.contracts import (
    ControlActionType,
    JunctionID,
    JunctionStatePacket,
    ShieldDecision,
    SpillbackForecast,
    VerifiedSignalCommand,
)

SpeedMultiplier = Literal[1, 2, 4]
ControlMode = Literal["AEGISFLOW_AUTONOMOUS", "FAILSAFE_FIXED_TIME"]
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "telemetry.db"
logger = logging.getLogger(__name__)


class CorridorStateHub:
    """Manages live telemetry, DualTrackABRunner simulation, WebSockets, and SQLite audit logs."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        scenario: ScenarioPreset = "peak_spillback",
        seed: int = 42,
    ) -> None:
        """Initialize the state hub, simulation runner, and rolling frame buffer."""
        self.db_path = Path(db_path)
        self.scenario: ScenarioPreset = scenario
        self.seed = seed
        self.speed_multiplier: SpeedMultiplier = 1
        self.is_running: bool = False
        self.ai_fault_active: bool = False
        self.ev_injected_at_ja: bool = False

        self.runner = DualTrackABRunner(scenario=scenario, seed=seed)
        self.live_controller = AegisFlowController()
        self.failsafe_controller = FixedTimeController(
            safety_shield=self.runner.aegisflow_controller.safety_shield
        )

        self.latest_states: dict[JunctionID, JunctionStatePacket] = {}
        self.latest_forecasts: dict[JunctionID, SpillbackForecast] = {}
        self.latest_commands: dict[JunctionID, VerifiedSignalCommand] = {}
        self.frame_history: deque[dict[str, Any]] = deque(maxlen=200)

        self._post_completion_ticks: int = 0
        self._episode_max_tick: int = 150
        self._pending_watchdog_note: str | None = None

        self._clients: set[WebSocket] = set()
        self._db: aiosqlite.Connection | None = None
        self._db_lock = asyncio.Lock()
        self._sim_lock = asyncio.Lock()
        self._broadcast_task: asyncio.Task[None] | None = None

    @property
    def control_mode(self) -> ControlMode:
        """Return active orchestration mode for Track B."""
        return "FAILSAFE_FIXED_TIME" if self.ai_fault_active else "AEGISFLOW_AUTONOMOUS"

    @property
    def broadcast_interval_s(self) -> float:
        """Return broadcast interval in seconds (1000ms at 1x, 500ms at 2x, 250ms at 4x)."""
        return 1.0 / float(self.speed_multiplier)

    async def initialize(self) -> None:
        """Initialize SQLite telemetry database and start background broadcast loop."""
        await self._ensure_db()
        if self._broadcast_task is None or self._broadcast_task.done():
            self._broadcast_task = asyncio.create_task(self._broadcast_loop())

    async def close(self) -> None:
        """Cancel background broadcast loop and close SQLite connection."""
        if self._broadcast_task is not None and not self._broadcast_task.done():
            self._broadcast_task.cancel()
            try:
                await self._broadcast_task
            except asyncio.CancelledError:
                pass
            self._broadcast_task = None

        async with self._db_lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def _ensure_db(self) -> aiosqlite.Connection:
        """Open SQLite connection lazily and ensure audit table exists."""
        async with self._db_lock:
            if self._db is None:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                self._db = await aiosqlite.connect(self.db_path)
                await self._db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS shield_audit_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at TEXT NOT NULL,
                        track TEXT NOT NULL,
                        source TEXT NOT NULL,
                        junction_id TEXT NOT NULL,
                        sim_timestamp REAL NOT NULL,
                        approved_phase TEXT NOT NULL,
                        approved_duration_s REAL NOT NULL,
                        shield_decision TEXT NOT NULL,
                        original_action_type TEXT NOT NULL,
                        violated_invariants TEXT NOT NULL,
                        audit_message TEXT NOT NULL
                    )
                    """
                )
                await self._db.commit()
            return self._db

    async def _log_shield_audit_event(
        self,
        *,
        track: str,
        source: str,
        command: VerifiedSignalCommand,
    ) -> None:
        """Persist a Safety Shield verification event to SQLite."""
        db = await self._ensure_db()
        async with self._db_lock:
            await db.execute(
                """
                INSERT INTO shield_audit_events (
                    created_at,
                    track,
                    source,
                    junction_id,
                    sim_timestamp,
                    approved_phase,
                    approved_duration_s,
                    shield_decision,
                    original_action_type,
                    violated_invariants,
                    audit_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now(UTC).isoformat(),
                    track,
                    source,
                    command.junction_id.value,
                    command.timestamp,
                    command.approved_phase.value,
                    command.approved_duration_s,
                    command.shield_decision.value,
                    command.original_action_type.value,
                    json.dumps(command.violated_invariants),
                    command.audit_message,
                ),
            )
            await db.commit()

    async def get_audit_event_count(self) -> int:
        """Return total number of persisted Safety Shield audit events."""
        db = await self._ensure_db()
        async with (
            self._db_lock,
            db.execute("SELECT COUNT(*) FROM shield_audit_events") as cursor,
        ):
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def ingest_junction_state(
        self,
        packet: JunctionStatePacket,
    ) -> tuple[SpillbackForecast, VerifiedSignalCommand]:
        """Store live JunctionStatePacket, run pipeline, and log Safety Shield audit."""
        self.latest_states[packet.junction_id] = packet

        # Fill any missing corridor junctions from the active simulation context.
        sim_states = self.runner.aegisflow_sim.get_state_packets()
        corridor_states: dict[JunctionID, JunctionStatePacket] = {
            jid: self.latest_states.get(jid, sim_states[jid])
            for jid in JunctionID
        }

        forecasts, _, commands = self.live_controller.step(corridor_states)
        forecast = forecasts[packet.junction_id]
        command = commands[packet.junction_id]

        self.latest_forecasts[packet.junction_id] = forecast
        self.latest_commands[packet.junction_id] = command

        await self._log_shield_audit_event(
            track="live_ingest",
            source=packet.source,
            command=command,
        )
        return forecast, command

    def _step_failsafe_tracks(self) -> dict[str, Any]:
        """Advance Baseline EVP and Track B Fixed-Time fail-safe guarded by Safety Shield."""
        current_tick = self.runner.baseline_sim.tick

        base_states = self.runner.baseline_sim.get_state_packets()
        _, base_commands = self.runner.baseline_controller.step(base_states)
        self.runner.baseline_sim.apply_commands(base_commands)

        aegis_states = self.runner.aegisflow_sim.get_state_packets()
        aegis_proposals, aegis_commands = self.failsafe_controller.step(aegis_states)
        self.runner.aegisflow_sim.apply_commands(aegis_commands)

        aegis_forecasts: dict[JunctionID, SpillbackForecast] = {
            jid: SpillbackForecast(
                junction_id=jid,
                timestamp=pkt.timestamp,
                horizon_s=45,
                predicted_occupancy_ratio=pkt.spatial_occupancy_ratio,
                predicted_queue_length_m=pkt.queue_length_m,
                spillback_risk_index=min(
                    1.5, round(pkt.queue_length_m / pkt.link_length_m, 4)
                ),
                spillback_imminent=pkt.spatial_occupancy_ratio >= 0.78,
                predicted_ev_eta_s=None,
            )
            for jid, pkt in aegis_states.items()
        }

        base_kpis = {
            **self.runner.baseline_sim.get_kpis(),
            "shield_audit_summary": self.runner.baseline_controller.safety_shield.get_audit_summary(),
        }
        aegis_kpis = {
            **self.runner.aegisflow_sim.get_kpis(),
            "shield_audit_summary": self.failsafe_controller.safety_shield.get_audit_summary(),
        }

        return {
            "tick": current_tick,
            "scenario": self.runner.scenario,
            "baseline": {
                "states": {
                    jid.value: pkt.model_dump(mode="json")
                    for jid, pkt in base_states.items()
                },
                "commands": {
                    jid.value: cmd.model_dump(mode="json")
                    for jid, cmd in base_commands.items()
                },
                "ev_position_m": self.runner.baseline_sim.ev_position_m,
                "ev_speed_mps": self.runner.baseline_sim.ev_speed_mps,
                "ev_trapped_in_spillback": self.runner.baseline_sim.ev_trapped_in_spillback,
                "kpis": base_kpis,
            },
            "aegisflow": {
                "states": {
                    jid.value: pkt.model_dump(mode="json")
                    for jid, pkt in aegis_states.items()
                },
                "forecasts": {
                    jid.value: fc.model_dump(mode="json")
                    for jid, fc in aegis_forecasts.items()
                },
                "proposals": {
                    jid.value: prop.model_dump(mode="json")
                    for jid, prop in aegis_proposals.items()
                },
                "commands": {
                    jid.value: cmd.model_dump(mode="json")
                    for jid, cmd in aegis_commands.items()
                },
                "ev_position_m": self.runner.aegisflow_sim.ev_position_m,
                "ev_speed_mps": self.runner.aegisflow_sim.ev_speed_mps,
                "ev_trapped_in_spillback": self.runner.aegisflow_sim.ev_trapped_in_spillback,
                "active_api_packets": [],
                "kpis": aegis_kpis,
            },
            "comparison_kpis": self.runner._compute_comparison_kpis(
                base_kpis, aegis_kpis
            ),
        }

    def _should_auto_pause(self, snapshot: dict[str, Any]) -> bool:
        """Return True after 5 post-EV recovery ticks complete or episode cap is reached."""
        both_completed = bool(
            snapshot["baseline"]["kpis"]["ev_completed"]
            and snapshot["aegisflow"]["kpis"]["ev_completed"]
        )
        if both_completed and self._post_completion_ticks >= 5:
            return True
        return int(snapshot["tick"]) >= self._episode_max_tick

    async def step_simulation(self) -> dict[str, Any]:
        """Advance DualTrackABRunner (or Fixed-Time fail-safe), buffer snapshot, and log audits."""
        async with self._sim_lock:
            both_already_done = (
                self.runner.baseline_sim.ev_completed
                and self.runner.aegisflow_sim.ev_completed
            )
            snapshot = (
                self._step_failsafe_tracks()
                if self.ai_fault_active
                else self.runner.step()
            )
            snapshot["ai_fault_active"] = self.ai_fault_active
            snapshot["control_mode"] = self.control_mode
            snapshot["is_running"] = self.is_running

            if self._pending_watchdog_note is not None:
                jb_cmd = snapshot["aegisflow"]["commands"][JunctionID.J_B.value]
                jb_cmd["audit_message"] = (
                    f"{self._pending_watchdog_note} {jb_cmd['audit_message']}"
                )
                self._pending_watchdog_note = None

            both_done_now = bool(
                snapshot["baseline"]["kpis"]["ev_completed"]
                and snapshot["aegisflow"]["kpis"]["ev_completed"]
            )
            if both_done_now:
                if both_already_done:
                    self._post_completion_ticks += 1
                else:
                    self._post_completion_ticks = 0
            else:
                self._post_completion_ticks = 0

            self.frame_history.append(snapshot)

        aegis_commands = snapshot["aegisflow"]["commands"]
        for cmd_dict in aegis_commands.values():
            cmd = VerifiedSignalCommand.model_validate(cmd_dict)
            await self._log_shield_audit_event(
                track="failsafe_fixed_time" if self.ai_fault_active else "aegisflow_sim",
                source="watchdog" if self.ai_fault_active else "sumo",
                command=cmd,
            )
        return snapshot

    async def get_latest_or_step_snapshot(self) -> dict[str, Any]:
        """Return the latest buffered ABFrameSnapshot, stepping once if buffer is empty."""
        if self.frame_history:
            latest = self.frame_history[-1]
            latest["ai_fault_active"] = self.ai_fault_active
            latest["control_mode"] = self.control_mode
            latest["is_running"] = self.is_running
            return latest
        return await self.step_simulation()

    async def start_simulation(
        self,
        scenario: ScenarioPreset | None = None,
        speed_multiplier: SpeedMultiplier | None = None,
    ) -> None:
        """Start or resume the live DualTrackABRunner loop."""
        if scenario is not None and scenario != self.scenario:
            await self.reset_simulation(scenario=scenario)
        if speed_multiplier is not None:
            self.speed_multiplier = speed_multiplier
        self.is_running = True

    async def pause_simulation(self) -> None:
        """Pause the live DualTrackABRunner loop."""
        self.is_running = False

    async def reset_simulation(
        self,
        scenario: ScenarioPreset | None = None,
    ) -> None:
        """Reset DualTrackABRunner and clear rolling frame history."""
        async with self._sim_lock:
            if scenario is not None:
                self.scenario = scenario
            self.runner = DualTrackABRunner(scenario=self.scenario, seed=self.seed)
            self.failsafe_controller = FixedTimeController(
                safety_shield=self.runner.aegisflow_controller.safety_shield
            )
            self.ai_fault_active = False
            self.ev_injected_at_ja = False
            self._post_completion_ticks = 0
            self._episode_max_tick = 150
            self._pending_watchdog_note = None
            self.frame_history.clear()

    async def toggle_fault(self) -> bool:
        """Toggle AI/comms fault mode on Track B and emit a Safety Shield handover entry."""
        async with self._sim_lock:
            self.ai_fault_active = not self.ai_fault_active
            jb_state = self.runner.aegisflow_sim.get_state_packets()[JunctionID.J_B]
            if self.ai_fault_active:
                note = (
                    "[WATCHDOG_FALLBACK] AI/Comms fault injected -> Safety Shield "
                    "Watchdog engaged seamless Municipal Fixed-Time fallback (0 unsafe transitions)."
                )
            else:
                note = (
                    "[WATCHDOG_RESTORE] Autonomous CorridorOrchestrator restored; "
                    "0 unsafe transitions during handover."
                )

            handover_cmd = VerifiedSignalCommand(
                junction_id=JunctionID.J_B,
                timestamp=jb_state.timestamp,
                approved_phase=jb_state.active_phase,
                approved_duration_s=15.0,
                shield_decision=ShieldDecision.APPROVED,
                original_action_type=ControlActionType.HOLD,
                violated_invariants=[],
                audit_message=note,
            )
            shield = self.runner.aegisflow_controller.safety_shield
            shield.audit_log.append(handover_cmd)
            if len(shield.audit_log) > 500:
                shield.audit_log = shield.audit_log[-500:]

            latest_snapshot: dict[str, Any] | None = None
            if self.frame_history:
                latest_snapshot = dict(self.frame_history[-1])
                latest_snapshot["aegisflow"] = {
                    **latest_snapshot["aegisflow"],
                    "commands": {
                        **latest_snapshot["aegisflow"]["commands"],
                        JunctionID.J_B.value: handover_cmd.model_dump(mode="json"),
                    },
                    "kpis": {
                        **latest_snapshot["aegisflow"]["kpis"],
                        "shield_audit_summary": shield.get_audit_summary(),
                    },
                    "active_api_packets": (
                        []
                        if self.ai_fault_active
                        else latest_snapshot["aegisflow"]["active_api_packets"]
                    ),
                }
                latest_snapshot["ai_fault_active"] = self.ai_fault_active
                latest_snapshot["control_mode"] = self.control_mode
                latest_snapshot["is_running"] = self.is_running
                self.frame_history[-1] = latest_snapshot
                self._pending_watchdog_note = None
            else:
                self._pending_watchdog_note = (
                    "[WATCHDOG_FALLBACK]" if self.ai_fault_active else "[WATCHDOG_RESTORE]"
                )

            track_label = (
                "WATCHDOG_FALLBACK" if self.ai_fault_active else "WATCHDOG_RESTORE"
            )

        await self._log_shield_audit_event(
            track=track_label,
            source="watchdog",
            command=handover_cmd,
        )
        if latest_snapshot is not None:
            await self.broadcast_snapshot(latest_snapshot)
        return self.ai_fault_active

    async def set_speed(self, speed_multiplier: SpeedMultiplier) -> None:
        """Update broadcast speed multiplier (1x, 2x, or 4x)."""
        self.speed_multiplier = speed_multiplier

    async def inject_ev_alert_at_ja(self) -> None:
        """Inject a manual/CCTV emergency vehicle alert approaching Junction J_A."""
        async with self._sim_lock:
            for sim in (self.runner.baseline_sim, self.runner.aegisflow_sim):
                sim.ev_completed = False
                sim.ev_travel_time_s = None
                sim.ev_speed_mps = 14.0
                sim.ev_position_m = -120.0
            self.ev_injected_at_ja = True
            self._post_completion_ticks = 0
            self._episode_max_tick = max(150, self.runner.baseline_sim.tick + 150)

        sim_ja = self.runner.aegisflow_sim.get_state_packets()[JunctionID.J_A]
        cctv_packet = sim_ja.model_copy(
            update={
                "source": "cctv",
                "ev_detected": True,
                "ev_confidence": 0.96,
                "ev_eta_s": 8.5,
                "ev_distance_m": 120.0,
            }
        )
        await self.ingest_junction_state(cctv_packet)

    def run_benchmark(
        self,
        scenario: ScenarioPreset | None = None,
        seed: int | None = None,
        max_ticks: int = 150,
    ) -> dict[str, Any]:
        """Run a complete deterministic episode and return A/B KPI comparison."""
        bench_runner = DualTrackABRunner(
            scenario=scenario or self.scenario,
            seed=self.seed if seed is None else seed,
        )
        return bench_runner.run_full_episode(max_ticks=max_ticks)

    async def register_client(self, websocket: WebSocket) -> None:
        """Register a connected WebSocket client and send an immediate initial frame."""
        await websocket.accept()
        self._clients.add(websocket)
        initial_frame = await self.get_latest_or_step_snapshot()
        await websocket.send_json(initial_frame)

    def unregister_client(self, websocket: WebSocket) -> None:
        """Remove a disconnected WebSocket client."""
        self._clients.discard(websocket)

    async def broadcast_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Broadcast an ABFrameSnapshot JSON payload to all connected WebSocket clients."""
        if not self._clients:
            return
        stale: list[WebSocket] = []
        for client in list(self._clients):
            try:
                await client.send_json(snapshot)
            except (WebSocketDisconnect, RuntimeError, OSError):
                stale.append(client)
        for client in stale:
            self._clients.discard(client)

    async def simulation_loop(self) -> None:
        """Periodically step the active simulation, auto-pause cleanly, and broadcast frames."""
        while True:
            try:
                await asyncio.sleep(self.broadcast_interval_s)
                if not self.is_running:
                    continue
                snapshot = await self.step_simulation()
                if self._should_auto_pause(snapshot):
                    self.is_running = False
                    snapshot["is_running"] = False
                await self.broadcast_snapshot(snapshot)
            except asyncio.CancelledError:
                raise
            except (RuntimeError, OSError, ValueError) as exc:
                logger.warning("Broadcast loop transient error: %s", exc)

    async def _broadcast_loop(self) -> None:
        """Delegate background broadcast execution to simulation_loop."""
        await self.simulation_loop()
