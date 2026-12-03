"""
OASIS Marketing Campaign Simulation Runner
Runs simulations in the background, records each Agent's actions, and supports real-time status monitoring
"""

import os
import sys
import json
import time
import threading
import subprocess
import signal
import atexit
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from queue import Queue

from ..config import Config
from ..utils.logger import get_logger
from ..utils.atomic_io import atomic_write_json
from .zep_graph_memory_updater import ZepGraphMemoryManager
from .simulation_ipc import SimulationIPCClient

logger = get_logger('mirofish.simulation_runner')

# Flag indicating whether cleanup function has been registered
_cleanup_registered = False

# Platform detection
IS_WINDOWS = sys.platform == 'win32'


class RunnerStatus(str, Enum):
    """Runner status"""
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class AgentAction:
    """Agent action record"""
    round_num: int
    timestamp: str
    platform: str  # twitter / reddit
    agent_id: int
    agent_name: str
    action_type: str  # CREATE_POST, LIKE_POST, etc.
    action_args: Dict[str, Any] = field(default_factory=dict)
    result: Optional[str] = None
    success: bool = True
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "round_num": self.round_num,
            "timestamp": self.timestamp,
            "platform": self.platform,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "action_type": self.action_type,
            "action_args": self.action_args,
            "result": self.result,
            "success": self.success,
        }


@dataclass
class RoundSummary:
    """Per-round summary"""
    round_num: int
    start_time: str
    end_time: Optional[str] = None
    simulated_hour: int = 0
    twitter_actions: int = 0
    reddit_actions: int = 0
    active_agents: List[int] = field(default_factory=list)
    actions: List[AgentAction] = field(default_factory=list)
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "round_num": self.round_num,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "simulated_hour": self.simulated_hour,
            "twitter_actions": self.twitter_actions,
            "reddit_actions": self.reddit_actions,
            "active_agents": self.active_agents,
            "actions_count": len(self.actions),
            "actions": [a.to_dict() for a in self.actions],
        }


@dataclass
class SimulationRunState:
    """Simulation run state (real-time)"""
    simulation_id: str
    runner_status: RunnerStatus = RunnerStatus.IDLE
    # Platforms this run was started with: "parallel" | "twitter" | "reddit"
    # (None for state files written before this field existed).
    platform: Optional[str] = None
    
    # Progress information
    current_round: int = 0
    total_rounds: int = 0
    simulated_hours: int = 0
    total_simulation_hours: int = 0

    # Per-platform independent rounds and simulated time (for dual-platform parallel display)
    twitter_current_round: int = 0
    reddit_current_round: int = 0
    twitter_simulated_hours: int = 0
    reddit_simulated_hours: int = 0
    
    # Platform status
    twitter_running: bool = False
    reddit_running: bool = False
    twitter_actions_count: int = 0
    reddit_actions_count: int = 0
    
    # Platform completion status (detected via simulation_end events in actions.jsonl)
    twitter_completed: bool = False
    reddit_completed: bool = False
    
    # Per-round summaries
    rounds: List[RoundSummary] = field(default_factory=list)

    # Recent actions (for frontend real-time display)
    recent_actions: List[AgentAction] = field(default_factory=list)
    max_recent_actions: int = 50
    
    # Timestamps
    started_at: Optional[str] = None
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    completed_at: Optional[str] = None
    
    # Error message
    error: Optional[str] = None

    # Process ID (for stopping)
    process_pid: Optional[int] = None

    # Id of the /start request that began this run; usage ties the run's
    # charge to it (see services/usage.py).
    attempt: Optional[str] = None
    
    def add_action(self, action: AgentAction):
        """Add action to the recent actions list"""
        self.recent_actions.insert(0, action)
        if len(self.recent_actions) > self.max_recent_actions:
            self.recent_actions = self.recent_actions[:self.max_recent_actions]
        
        if action.platform == "twitter":
            self.twitter_actions_count += 1
        else:
            self.reddit_actions_count += 1
        
        self.updated_at = datetime.now().isoformat()
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "simulation_id": self.simulation_id,
            "runner_status": self.runner_status.value,
            "platform": self.platform,
            "current_round": self.current_round,
            "total_rounds": self.total_rounds,
            "simulated_hours": self.simulated_hours,
            "total_simulation_hours": self.total_simulation_hours,
            "progress_percent": round(self.current_round / max(self.total_rounds, 1) * 100, 1),
            # Per-platform independent rounds and time
            "twitter_current_round": self.twitter_current_round,
            "reddit_current_round": self.reddit_current_round,
            "twitter_simulated_hours": self.twitter_simulated_hours,
            "reddit_simulated_hours": self.reddit_simulated_hours,
            "twitter_running": self.twitter_running,
            "reddit_running": self.reddit_running,
            "twitter_completed": self.twitter_completed,
            "reddit_completed": self.reddit_completed,
            "twitter_actions_count": self.twitter_actions_count,
            "reddit_actions_count": self.reddit_actions_count,
            "total_actions_count": self.twitter_actions_count + self.reddit_actions_count,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "error": self.error,
            "process_pid": self.process_pid,
            "attempt": self.attempt,
        }
    
    def to_detail_dict(self) -> Dict[str, Any]:
        """Detailed info including recent actions"""
        result = self.to_dict()
        result["recent_actions"] = [a.to_dict() for a in self.recent_actions]
        result["rounds_count"] = len(self.rounds)
        return result


class SimulationRunner:
    """
    Marketing Campaign Simulation Runner

    Responsibilities:
    1. Run OASIS marketing campaign simulations in background processes
    2. Parse run logs and record each Agent's actions
    3. Provide real-time status query interface
    4. Support pause/stop/resume operations
    """
    
    # Run state storage directory
    RUN_STATE_DIR = os.path.join(
        os.path.dirname(__file__),
        '../../uploads/simulations'
    )
    
    # Scripts directory
    SCRIPTS_DIR = os.path.join(
        os.path.dirname(__file__),
        '../../scripts'
    )

    # How much of its own history each agent keeps; the script maps these to
    # token caps (AGENT_MEMORY_LEVELS in run_parallel_simulation.py).
    AGENT_MEMORY_LEVELS = ("light", "medium", "heavy")

    # In-memory run states
    _run_states: Dict[str, SimulationRunState] = {}
    _processes: Dict[str, subprocess.Popen] = {}
    _action_queues: Dict[str, Queue] = {}
    _monitor_threads: Dict[str, threading.Thread] = {}
    _stdout_files: Dict[str, Any] = {}  # Store stdout file handles
    _stderr_files: Dict[str, Any] = {}  # Store stderr file handles
    
    # Graph memory update configuration
    _graph_memory_enabled: Dict[str, bool] = {}  # simulation_id -> enabled

    # Serializes the start check-and-reserve so two concurrent /start requests
    # can't both pass the "already running" check and spawn duplicate processes.
    _start_lock = threading.Lock()
    # Guards _processes ownership changes against concurrent monitor writes.
    _state_lock = threading.RLock()
    
    @classmethod
    def get_run_state(cls, simulation_id: str) -> Optional[SimulationRunState]:
        """Get run state"""
        if simulation_id in cls._run_states:
            return cls._run_states[simulation_id]
        
        # Try to load from file
        state = cls._load_run_state(simulation_id)
        if state:
            cls._run_states[simulation_id] = state
        return state
    
    @classmethod
    def _load_run_state(cls, simulation_id: str) -> Optional[SimulationRunState]:
        """Load run state from file"""
        state_file = os.path.join(cls.RUN_STATE_DIR, simulation_id, "run_state.json")
        if not os.path.exists(state_file):
            return None
        
        try:
            with open(state_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            
            state = SimulationRunState(
                simulation_id=simulation_id,
                runner_status=RunnerStatus(data.get("runner_status", "idle")),
                platform=data.get("platform"),
                current_round=data.get("current_round", 0),
                total_rounds=data.get("total_rounds", 0),
                simulated_hours=data.get("simulated_hours", 0),
                total_simulation_hours=data.get("total_simulation_hours", 0),
                # Per-platform independent rounds and time
                twitter_current_round=data.get("twitter_current_round", 0),
                reddit_current_round=data.get("reddit_current_round", 0),
                twitter_simulated_hours=data.get("twitter_simulated_hours", 0),
                reddit_simulated_hours=data.get("reddit_simulated_hours", 0),
                twitter_running=data.get("twitter_running", False),
                reddit_running=data.get("reddit_running", False),
                twitter_completed=data.get("twitter_completed", False),
                reddit_completed=data.get("reddit_completed", False),
                twitter_actions_count=data.get("twitter_actions_count", 0),
                reddit_actions_count=data.get("reddit_actions_count", 0),
                started_at=data.get("started_at"),
                updated_at=data.get("updated_at", datetime.now().isoformat()),
                completed_at=data.get("completed_at"),
                error=data.get("error"),
                process_pid=data.get("process_pid"),
                attempt=data.get("attempt"),
            )
            
            # Load recent actions
            actions_data = data.get("recent_actions", [])
            for a in actions_data:
                state.recent_actions.append(AgentAction(
                    round_num=a.get("round_num", 0),
                    timestamp=a.get("timestamp", ""),
                    platform=a.get("platform", ""),
                    agent_id=a.get("agent_id", 0),
                    agent_name=a.get("agent_name", ""),
                    action_type=a.get("action_type", ""),
                    action_args=a.get("action_args", {}),
                    result=a.get("result"),
                    success=a.get("success", True),
                ))

            # Reconcile stale in-progress state left by a previous backend
            # process. Reaching _load_run_state means this sim is not managed by
            # the current process (get_run_state checks the live cache first), so
            # any in-progress status was persisted before a crash/restart and its
            # subprocess is gone. Leaving it as RUNNING would block new starts
            # forever (start_simulation's "already running" guard). Mark it
            # interrupted so the system can move on. (We do not kill by the
            # persisted pid — it may have been reused by an unrelated process.)
            interrupted_statuses = (
                RunnerStatus.STARTING,
                RunnerStatus.RUNNING,
                RunnerStatus.PAUSED,
                RunnerStatus.STOPPING,
            )
            if state.runner_status in interrupted_statuses and simulation_id not in cls._processes:
                logger.warning(
                    f"Reconciling stale '{state.runner_status.value}' state for "
                    f"{simulation_id} left by a previous backend process "
                    f"(persisted pid={state.process_pid}); marking as failed."
                )
                state.runner_status = RunnerStatus.FAILED
                state.twitter_running = False
                state.reddit_running = False
                state.error = (
                    "Interrupted: the backend restarted while this simulation "
                    "was in progress."
                )
                if not state.completed_at:
                    state.completed_at = datetime.now().isoformat()
                cls._save_run_state(state)

            return state
        except Exception as e:
            logger.error(f"Failed to load run state: {str(e)}")
            return None
    
    @classmethod
    def _save_run_state(cls, state: SimulationRunState, owner: Optional[subprocess.Popen] = None) -> bool:
        """Persist run state.
        
        When ``owner`` is given the write only happens while that process is
        still the simulation's current process: a monitor left over from a
        previous run must never overwrite the state of the run that replaced it.
        Returns False when the write was skipped for that reason.
        """
        with cls._state_lock:
            if owner is not None and cls._processes.get(state.simulation_id) is not owner:
                return False
            sim_dir = os.path.join(cls.RUN_STATE_DIR, state.simulation_id)
            os.makedirs(sim_dir, exist_ok=True)
            state_file = os.path.join(sim_dir, "run_state.json")

            # Atomic write so a concurrent reader (status endpoints, IPC peer)
            # never observes a torn run_state.json.
            atomic_write_json(state_file, state.to_detail_dict())

            cls._run_states[state.simulation_id] = state
            return True

    @classmethod
    def _max_concurrent_simulations(cls) -> int:
        try:
            return max(1, int(getattr(
                Config, 'MAX_CONCURRENT_SIMULATIONS',
                os.environ.get('SIMSEND_MAX_CONCURRENT_SIMULATIONS', 2)
            )))
        except (TypeError, ValueError):
            return 2

    @classmethod
    def _live_process(cls, simulation_id: str) -> Optional[subprocess.Popen]:
        process = cls._processes.get(simulation_id)
        if process is not None and process.poll() is None:
            return process
        return None

    @classmethod
    def _kill_live_process(cls, simulation_id: str, join_timeout: float = 15.0) -> bool:
        """Terminate any live subprocess for this simulation and wait for its monitor.

        Covers processes the status no longer calls "running" — notably a
        COMPLETED simulation still waiting for interview commands. Returns True
        if a process was terminated.
        """
        process = cls._live_process(simulation_id)
        killed = False
        if process is not None:
            logger.info(f"Terminating previous simulation process: {simulation_id}, pid={process.pid}")
            try:
                cls._terminate_process(process, simulation_id)
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.warning(f"Failed to terminate process tree for {simulation_id}: {e}; killing")
                try:
                    process.kill()
                except Exception:
                    pass
            killed = True

        monitor = cls._monitor_threads.get(simulation_id)
        if monitor is not None and monitor.is_alive() and monitor is not threading.current_thread():
            monitor.join(timeout=join_timeout)
            if monitor.is_alive():
                logger.warning(f"Monitor thread for {simulation_id} did not exit within {join_timeout}s")
        return killed

    @classmethod
    def _signal_process(cls, process: subprocess.Popen, sig) -> None:
        """Signal the process's whole group (Unix) without waiting; kill() on Windows."""
        try:
            if IS_WINDOWS:
                process.kill()
            else:
                os.killpg(os.getpgid(process.pid), sig)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                process.kill()
            except Exception:
                pass

    @classmethod
    def discard_simulations(cls, simulation_ids, grace: float = 2.0) -> None:
        """Kill these simulations' processes and forget them, before their data is deleted.

        Each process is first taken out of the registries, so its monitor can no
        longer write run state (which would recreate the directory). Then
        SIGTERM, and SIGKILL for what is still alive after ``grace`` seconds:
        the whole call stays well inside a caller's 10 s budget. Raises if a
        process is still alive at the end.
        """
        ids = set(simulation_ids)
        with cls._state_lock:
            taken = {sid: cls._processes.pop(sid) for sid in ids if sid in cls._processes}
            handles = [cls._stdout_files.pop(sid, None) for sid in ids]
            handles += [cls._stderr_files.pop(sid, None) for sid in ids]
            monitors = [cls._monitor_threads.pop(sid, None) for sid in ids]
            for sid in ids:
                cls._action_queues.pop(sid, None)
                cls._run_states.pop(sid, None)

        live = {sid: p for sid, p in taken.items() if p.poll() is None}
        for sid, process in live.items():
            logger.info(f"Killing simulation process for deletion: {sid}, pid={process.pid}")
            cls._signal_process(process, signal.SIGTERM)
        deadline = time.monotonic() + grace
        survivors = []
        for sid, process in live.items():
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                cls._signal_process(process, getattr(signal, 'SIGKILL', signal.SIGTERM))
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    survivors.append(sid)

        for sid in ids:
            cls._stop_graph_updater(sid, wait=False)
        for handle in handles:
            if handle:
                try:
                    handle.close()
                except Exception:
                    pass
        for monitor in monitors:
            if monitor is not None and monitor.is_alive() and monitor is not threading.current_thread():
                # It can no longer write; a short join only tidies up.
                monitor.join(timeout=0.5)
        if survivors:
            raise RuntimeError(f"Simulation process(es) would not exit: {', '.join(sorted(survivors))}")

    @classmethod
    def _archive_previous_run_logs(cls, sim_dir: str):
        """Move the previous run's action logs aside.

        The monitor reads actions.jsonl from offset 0, so leftovers from an
        earlier run would replay its simulation_end (instantly marking the new
        run COMPLETED) and re-send its activities to Zep.
        """
        for platform in ("twitter", "reddit"):
            log_path = os.path.join(sim_dir, platform, "actions.jsonl")
            if os.path.exists(log_path):
                try:
                    os.replace(log_path, os.path.join(sim_dir, platform, "actions.prev.jsonl"))
                except OSError as e:
                    raise RuntimeError(f"Cannot archive previous action log {log_path}: {e}") from e

    @classmethod
    def _stop_graph_updater(cls, simulation_id: str, wait: bool = True):
        """Stop the Zep updater. wait=False flushes in the background (request paths)."""
        if cls._graph_memory_enabled.pop(simulation_id, False):
            try:
                ZepGraphMemoryManager.stop_updater(simulation_id, wait=wait)
                logger.info(f"Graph memory update stopped: simulation_id={simulation_id}")
            except Exception as e:
                logger.error(f"Failed to stop graph memory updater: {e}")
    
    @classmethod
    def start_simulation(
        cls,
        simulation_id: str,
        platform: str = "parallel",  # twitter / reddit / parallel
        max_rounds: int = None,  # Max simulation rounds (optional, to truncate overly long simulations)
        enable_graph_memory_update: bool = False,  # Whether to update activities to Zep graph
        graph_id: str = None,  # Zep graph ID (required when graph update is enabled)
        agent_memory: str = None,  # light / medium / heavy (optional)
        attempt: Optional[str] = None,  # id of this start, kept in the run state
    ) -> SimulationRunState:
        """
        Start simulation

        Args:
            simulation_id: Simulation ID
            platform: Running platform (twitter/reddit/parallel)
            max_rounds: Max simulation rounds (optional, to truncate overly long simulations)
            enable_graph_memory_update: Whether to dynamically update Agent activities to Zep graph
            graph_id: Zep graph ID (required when graph update is enabled)
            agent_memory: How much history each agent keeps (light/medium/heavy);
                when omitted the script uses SWARM_CONTEXT_TOKEN_LIMIT or medium
            attempt: Id of this start request, saved as the run state's ``attempt``

        Returns:
            SimulationRunState
        """
        # ---- Validate everything before touching any state ----
        if platform not in ("twitter", "reddit", "parallel"):
            raise ValueError(f"Unsupported platform: {platform}")
        if enable_graph_memory_update and not graph_id:
            raise ValueError("graph_id is required when graph memory update is enabled")
        if agent_memory is not None and agent_memory not in cls.AGENT_MEMORY_LEVELS:
            raise ValueError(f"Unsupported agent memory level: {agent_memory}")

        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        config_path = os.path.join(sim_dir, "simulation_config.json")
        if not os.path.exists(config_path):
            raise ValueError("Simulation config does not exist, please call the /prepare endpoint first")
        
        script_path = os.path.join(cls.SCRIPTS_DIR, "run_parallel_simulation.py")
        if not os.path.exists(script_path):
            raise ValueError(f"Script does not exist: {script_path}")
        
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
        
        time_config = config.get("time_config", {})
        total_hours = time_config.get("total_simulation_hours", 72)
        minutes_per_round = max(int(time_config.get("minutes_per_round", 30) or 30), 1)
        total_rounds = int(total_hours * 60 / minutes_per_round)
        if max_rounds is not None and max_rounds > 0:
            original_rounds = total_rounds
            total_rounds = min(total_rounds, max_rounds)
            if total_rounds < original_rounds:
                logger.info(f"Rounds truncated: {original_rounds} -> {total_rounds} (max_rounds={max_rounds})")
        
        # ---- Check-and-reserve atomically so two concurrent /start requests
        # can't both pass the check and spawn duplicate subprocesses. ----
        with cls._start_lock:
            # An in-progress state refuses whether or not a process is live yet:
            # a start that saved STARTING spawns its process only after this lock
            # is released. A state left in progress by a previous backend is
            # loaded as FAILED, and a start that fails sets FAILED, so neither
            # blocks for ever.
            existing = cls.get_run_state(simulation_id)
            if existing and existing.runner_status in (
                    RunnerStatus.STARTING, RunnerStatus.RUNNING, RunnerStatus.PAUSED):
                raise ValueError(f"Simulation already running: {simulation_id}")
        
            running = [sid for sid in list(cls._processes) if sid != simulation_id and cls._live_process(sid)]
            limit = cls._max_concurrent_simulations()
            if len(running) >= limit:
                raise ValueError(
                    f"Too many simulations running ({len(running)}/{limit}). "
                    "Stop one or wait for it to finish before starting another."
                )
        
            # A previous process may still be alive (e.g. a COMPLETED run that
            # waits for interviews). It holds the DBs and its monitor would keep
            # writing state, so shut it down before starting over.
            cls._kill_live_process(simulation_id)
            
            state = SimulationRunState(
                simulation_id=simulation_id,
                runner_status=RunnerStatus.STARTING,
                platform=platform,
                total_rounds=total_rounds,
                total_simulation_hours=total_hours,
                started_at=datetime.now().isoformat(),
                attempt=attempt,
            )
            cls._save_run_state(state)

        main_log_file = None
        try:
            cls._archive_previous_run_logs(sim_dir)

            if enable_graph_memory_update:
                try:
                    ZepGraphMemoryManager.create_updater(simulation_id, graph_id)
                    cls._graph_memory_enabled[simulation_id] = True
                    logger.info(f"Graph memory update enabled: simulation_id={simulation_id}, graph_id={graph_id}")
                except Exception as e:
                    logger.error(f"Failed to create graph memory updater: {e}")
                    cls._graph_memory_enabled[simulation_id] = False
            else:
                cls._graph_memory_enabled[simulation_id] = False
        
            if platform in ("twitter", "parallel"):
                state.twitter_running = True
            if platform in ("reddit", "parallel"):
                state.reddit_running = True
        
            cmd = [sys.executable, script_path, "--config", config_path]
            if platform == "twitter":
                cmd.append("--twitter-only")
            elif platform == "reddit":
                cmd.append("--reddit-only")
            if max_rounds is not None and max_rounds > 0:
                cmd.extend(["--max-rounds", str(max_rounds)])
            if agent_memory:
                cmd.extend(["--agent-memory", agent_memory])

            # stdout/stderr go to a file so a full pipe buffer can never block the child
            main_log_path = os.path.join(sim_dir, "simulation.log")
            main_log_file = open(main_log_path, 'w', encoding='utf-8')
            
            # UTF-8 everywhere: some third-party libraries (OASIS) open files
            # without an explicit encoding.
            env = os.environ.copy()
            env['PYTHONUTF8'] = '1'
            env['PYTHONIOENCODING'] = 'utf-8'
            # OASIS reads follower counts through get_db_path(), which ignores the platform's
            # database and otherwise creates a folder inside its own installed package. That
            # package is read-only in the Docker image, so point it at a file the run owns.
            # The counts it reads stay 0, as they always have.
            env['OASIS_DB_PATH'] = os.path.join(sim_dir, 'oasis_fallback.db')
            
            # start_new_session=True gives the child its own process group so the
            # whole tree can be terminated with os.killpg on Unix.
            process = subprocess.Popen(
                cmd,
                cwd=sim_dir,
                stdout=main_log_file,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                bufsize=1,
                env=env,
                start_new_session=True,
            )
            
            with cls._state_lock:
                cls._stdout_files[simulation_id] = main_log_file
                cls._stderr_files[simulation_id] = None
                cls._processes[simulation_id] = process
                state.process_pid = process.pid
                state.runner_status = RunnerStatus.RUNNING
                cls._save_run_state(state)
            
            monitor_thread = threading.Thread(
                target=cls._monitor_simulation,
                args=(simulation_id, process, state),
                daemon=True,
                name=f"sim-monitor-{simulation_id}",
            )
            cls._monitor_threads[simulation_id] = monitor_thread
            monitor_thread.start()
            
            logger.info(f"Simulation started successfully: {simulation_id}, pid={process.pid}, platform={platform}")
            
        except Exception as e:
            # Never leave the simulation stuck in STARTING: that would make every
            # later start fail with "already running".
            logger.error(f"Failed to start simulation {simulation_id}: {e}")
            cls._stop_graph_updater(simulation_id, wait=False)
            process = cls._processes.get(simulation_id)
            if process is not None and process.poll() is None:
                try:
                    cls._terminate_process(process, simulation_id, timeout=5)
                except Exception:
                    pass
            cls._processes.pop(simulation_id, None)
            if main_log_file is not None:
                try:
                    main_log_file.close()
                except Exception:
                    pass
            cls._stdout_files.pop(simulation_id, None)
            state.runner_status = RunnerStatus.FAILED
            state.twitter_running = False
            state.reddit_running = False
            state.error = f"Failed to start: {e}"
            state.completed_at = datetime.now().isoformat()
            cls._save_run_state(state)
            raise
        
        return state
    
    # Seconds between monitor passes while the simulation is running, and once
    # it only waits for interview commands.
    MONITOR_INTERVAL = 2.0
    MONITOR_IDLE_INTERVAL = 10.0
    # Consecutive monitor errors tolerated before the child is terminated.
    MONITOR_MAX_CONSECUTIVE_ERRORS = 10

    @classmethod
    def _monitor_simulation(cls, simulation_id: str, process: subprocess.Popen = None,
                            state: SimulationRunState = None):
        """Monitor one run's subprocess and parse its action logs.

        The monitor only writes state while ``process`` is still the
        simulation's current process (see _save_run_state(owner=...)).
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        twitter_actions_log = os.path.join(sim_dir, "twitter", "actions.jsonl")
        reddit_actions_log = os.path.join(sim_dir, "reddit", "actions.jsonl")
        
        process = process or cls._processes.get(simulation_id)
        state = state or cls.get_run_state(simulation_id)
        if not process or not state:
            return
        
        positions = {"twitter": 0, "reddit": 0}
        
        def read_logs() -> bool:
            changed = False
            for platform, path in (("twitter", twitter_actions_log), ("reddit", reddit_actions_log)):
                if os.path.exists(path):
                    new_pos = cls._read_action_log(path, positions[platform], state, platform)
                    if new_pos != positions[platform]:
                        positions[platform] = new_pos
                        changed = True
            return changed

        consecutive_errors = 0
        try:
            while process.poll() is None:
                if cls._processes.get(simulation_id) is not process:
                    return  # superseded by a newer run
                try:
                    if read_logs() or consecutive_errors:
                        cls._save_run_state(state, owner=process)
                    consecutive_errors = 0
                except Exception as e:
                    consecutive_errors += 1
                    logger.warning(
                        f"Monitor pass failed for {simulation_id} "
                        f"({consecutive_errors}/{cls.MONITOR_MAX_CONSECUTIVE_ERRORS}): {e}"
                    )
                    if consecutive_errors >= cls.MONITOR_MAX_CONSECUTIVE_ERRORS:
                        # Can't track the child any more: terminate it rather than
                        # leave an orphan nobody can stop.
                        logger.error(f"Monitor giving up on {simulation_id}; terminating subprocess")
                        state.error = f"Monitor failed repeatedly: {e}"
                        with cls._state_lock:
                            if cls._processes.get(simulation_id) is process:
                                state.runner_status = RunnerStatus.STOPPING
                        try:
                            cls._terminate_process(process, simulation_id, timeout=5)
                        except Exception as kill_err:
                            logger.error(f"Failed to terminate {simulation_id}: {kill_err}")
                        break
                waiting_for_interviews = state.runner_status == RunnerStatus.COMPLETED
                time.sleep(cls.MONITOR_IDLE_INTERVAL if waiting_for_interviews else cls.MONITOR_INTERVAL)
                
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            try:
                read_logs()
            except Exception as e:
                logger.warning(f"Final log read failed for {simulation_id}: {e}")
                
            cls._finalize_run_state(state, process.returncode, sim_dir)
            cls._save_run_state(state, owner=process)
            
        except Exception as e:
            logger.error(f"Monitor thread exception: {simulation_id}, error={e}")
            state.runner_status = RunnerStatus.FAILED
            state.error = str(e)
            try:
                if process.poll() is None:
                    cls._terminate_process(process, simulation_id, timeout=5)
                cls._save_run_state(state, owner=process)
            except Exception as inner:
                logger.error(f"Monitor cleanup failed for {simulation_id}: {inner}")
            
        finally:
            cls._release_run(simulation_id, process, sim_dir)
            
    @classmethod
    def _finalize_run_state(cls, state: SimulationRunState, exit_code: Optional[int], sim_dir: str):
        """Decide the terminal status of a run whose process has exited."""
        if state.runner_status in (RunnerStatus.STOPPING, RunnerStatus.STOPPED):
            # A requested stop kills the process; don't call that a failure.
            state.runner_status = RunnerStatus.STOPPED
            logger.info(f"Simulation stopped by request: {state.simulation_id}")
        elif cls._check_all_platforms_completed(state):
            # Every round ran. How the interview-wait phase ended afterwards
            # (idle timeout, close_env, replaced by a new run) doesn't change that.
            state.runner_status = RunnerStatus.COMPLETED
            logger.info(f"Simulation completed: {state.simulation_id} (exit code {exit_code})")
        elif cls._shutting_down or exit_code == 143 or (exit_code is not None and exit_code < 0):
            state.runner_status = RunnerStatus.STOPPED
            state.error = state.error or f"Simulation process was interrupted (exit code {exit_code})"
            logger.warning(f"Simulation interrupted: {state.simulation_id}, exit_code={exit_code}")
        else:
            state.runner_status = RunnerStatus.FAILED
            if exit_code == 0:
                detail = "process exited before all platforms finished"
            else:
                detail = f"process exit code {exit_code}"
            log_tail = ""
            try:
                main_log_path = os.path.join(sim_dir, "simulation.log")
                if os.path.exists(main_log_path):
                    with open(main_log_path, 'r', encoding='utf-8', errors='replace') as f:
                        log_tail = f.read()[-2000:]
            except Exception:
                pass
            prefix = f"{state.error}; " if state.error else ""
            state.error = f"{prefix}{detail}" + (f"\n{log_tail}" if log_tail else "")
            logger.error(f"Simulation failed: {state.simulation_id}, {detail}")
        if not state.completed_at:
            state.completed_at = datetime.now().isoformat()
        state.twitter_running = False
        state.reddit_running = False

    @classmethod
    def _release_run(cls, simulation_id: str, process: subprocess.Popen, sim_dir: str):
        """Release per-run resources, but only if this process still owns the run."""
        with cls._state_lock:
            if cls._processes.get(simulation_id) is not process:
                return  # a newer run took over; its resources are not ours
            cls._processes.pop(simulation_id, None)
            cls._action_queues.pop(simulation_id, None)
            stdout_file = cls._stdout_files.pop(simulation_id, None)
            stderr_file = cls._stderr_files.pop(simulation_id, None)

        # The subprocess writes env_status "stopped" on a clean exit but never on
        # an unclean death, which would leave interviews hanging until timeout.
        try:
            status_file = os.path.join(sim_dir, "env_status.json")
            if os.path.exists(status_file):
                atomic_write_json(status_file, {
                    "status": "stopped",
                    "timestamp": datetime.now().isoformat(),
                    "reason": "process_exited",
                })
        except Exception as e:
            logger.warning(f"Failed to mark env stopped for {simulation_id}: {e}")

        cls._stop_graph_updater(simulation_id)

        for handle in (stdout_file, stderr_file):
            if handle:
                try:
                    handle.close()
                except Exception:
                    pass
    
    @classmethod
    def _read_action_log(
        cls, 
        log_path: str, 
        position: int, 
        state: SimulationRunState,
        platform: str
    ) -> int:
        """
        Read action log file

        Args:
            log_path: Log file path
            position: Last read position
            state: Run state object
            platform: Platform name (twitter/reddit)

        Returns:
            New read position
        """
        graph_updater = None
        if cls._graph_memory_enabled.get(state.simulation_id, False):
            graph_updater = ZepGraphMemoryManager.get_updater(state.simulation_id)
        
        try:
            with open(log_path, 'r', encoding='utf-8') as f:
                f.seek(position)
                last_good_pos = position
                while True:
                    raw = f.readline()
                    if not raw:
                        break
                    if not raw.endswith('\n'):
                        # Partial line: the subprocess hasn't flushed the newline
                        # yet. Re-read it complete on the next pass.
                        break
                    last_good_pos = f.tell()
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        action_data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                            
                    if "event_type" in action_data:
                        cls._apply_event(state, platform, action_data)
                        continue
                                
                    action = AgentAction(
                        round_num=action_data.get("round", 0),
                        timestamp=action_data.get("timestamp", datetime.now().isoformat()),
                        platform=platform,
                        agent_id=action_data.get("agent_id", 0),
                        agent_name=action_data.get("agent_name", ""),
                        action_type=action_data.get("action_type", ""),
                        action_args=action_data.get("action_args", {}),
                        result=action_data.get("result"),
                        success=action_data.get("success", True),
                    )
                    state.add_action(action)
                                    
                    if action.round_num and action.round_num > state.current_round:
                        state.current_round = action.round_num
                                
                    if graph_updater:
                        graph_updater.add_activity_from_dict(action_data, platform)
                return last_good_pos
        except Exception as e:
            logger.warning(f"Failed to read action log: {log_path}, error={e}")
            return position
    
    @classmethod
    def _apply_event(cls, state: SimulationRunState, platform: str, event: Dict[str, Any]):
        """Apply a lifecycle event from actions.jsonl to the run state."""
        event_type = event.get("event_type")

        if event_type == "simulation_end":
            if platform == "twitter":
                state.twitter_completed = True
                state.twitter_running = False
            elif platform == "reddit":
                state.reddit_completed = True
                state.reddit_running = False
            logger.info(
                f"{platform} simulation completed: {state.simulation_id}, "
                f"total_rounds={event.get('total_rounds')}, total_actions={event.get('total_actions')}"
            )
            if cls._check_all_platforms_completed(state):
                state.runner_status = RunnerStatus.COMPLETED
                state.completed_at = datetime.now().isoformat()
                logger.info(f"All platform simulations completed: {state.simulation_id}")

        elif event_type in ("simulation_failed", "simulation_stopped"):
            if platform == "twitter":
                state.twitter_running = False
            elif platform == "reddit":
                state.reddit_running = False
            rounds_done = event.get("rounds_completed", 0)
            if event_type == "simulation_failed":
                message = f"{platform} failed after {rounds_done}/{event.get('total_rounds')} rounds: {event.get('error')}"
            else:
                message = f"{platform} stopped after {rounds_done}/{event.get('total_rounds')} rounds"
            state.error = f"{state.error}; {message}" if state.error else message
            logger.warning(f"Simulation {event_type}: {state.simulation_id}: {message}")

        elif event_type == "round_end":
            round_num = event.get("round", 0)
            simulated_hours = event.get("simulated_hours", 0)
            if platform == "twitter":
                state.twitter_current_round = max(state.twitter_current_round, round_num)
                state.twitter_simulated_hours = simulated_hours
            elif platform == "reddit":
                state.reddit_current_round = max(state.reddit_current_round, round_num)
                state.reddit_simulated_hours = simulated_hours
            state.current_round = max(state.current_round, round_num)
            state.simulated_hours = max(state.twitter_simulated_hours, state.reddit_simulated_hours)

    @classmethod
    def _expected_platforms(cls, state: SimulationRunState) -> List[str]:
        if state.platform == "twitter":
            return ["twitter"]
        if state.platform == "reddit":
            return ["reddit"]
        if state.platform == "parallel":
            return ["twitter", "reddit"]
        # Legacy state without a platform: infer from which logs exist
        sim_dir = os.path.join(cls.RUN_STATE_DIR, state.simulation_id)
        return [p for p in ("twitter", "reddit")
                if os.path.exists(os.path.join(sim_dir, p, "actions.jsonl"))]

    @classmethod
    def _check_all_platforms_completed(cls, state: SimulationRunState) -> bool:
        """True when every platform this run was started with has logged simulation_end."""
        expected = cls._expected_platforms(state)
        if not expected:
            return False
        done = {"twitter": state.twitter_completed, "reddit": state.reddit_completed}
        return all(done[p] for p in expected)
    
    @classmethod
    def _terminate_process(cls, process: subprocess.Popen, simulation_id: str, timeout: int = 10):
        """
        Cross-platform process and child process termination

        Args:
            process: Process to terminate
            simulation_id: Simulation ID (for logging)
            timeout: Timeout in seconds to wait for process exit
        """
        if process.poll() is not None:
            return
        if IS_WINDOWS:
            # The child has no console window, so a polite taskkill (WM_CLOSE)
            # never reaches it. Force-kill the whole tree directly.
            logger.info(f"Terminating process tree (Windows): simulation={simulation_id}, pid={process.pid}")
            try:
                subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                    capture_output=True,
                    timeout=10
                )
                process.wait(timeout=timeout)
            except Exception as e:
                logger.warning(f"taskkill failed, falling back to kill(): {e}")
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        else:
            # start_new_session=True made the child a process-group leader
            pgid = os.getpgid(process.pid)
            logger.info(f"Terminating process group (Unix): simulation={simulation_id}, pgid={pgid}")
            os.killpg(pgid, signal.SIGTERM)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning(f"Process group not responding to SIGTERM, force terminating: {simulation_id}")
                os.killpg(pgid, signal.SIGKILL)
                process.wait(timeout=5)

    # Set once the server starts shutting down, so runs killed by the shutdown are
    # recorded as STOPPED rather than FAILED.
    _shutting_down = False

    @classmethod
    def _signal_children(cls):
        """Send a termination signal to every child without waiting (signal-handler safe)."""
        cls._shutting_down = True
        for simulation_id, process in list(cls._processes.items()):
            try:
                if process.poll() is not None:
                    continue
                if IS_WINDOWS:
                    subprocess.Popen(
                        ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                else:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except Exception:
                pass
    
    @classmethod
    def stop_simulation(cls, simulation_id: str) -> SimulationRunState:
        """Stop simulation"""
        state = cls.get_run_state(simulation_id)
        if not state:
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        if state.runner_status not in [RunnerStatus.RUNNING, RunnerStatus.PAUSED, RunnerStatus.STARTING]:
            raise ValueError(f"Simulation not running: {simulation_id}, status={state.runner_status}")
        
        state.runner_status = RunnerStatus.STOPPING
        cls._save_run_state(state)
        
        process = cls._processes.get(simulation_id)
        if process and process.poll() is None:
            try:
                cls._terminate_process(process, simulation_id)
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.error(f"Failed to terminate process group: {simulation_id}, error={e}")
                try:
                    process.kill()
                except Exception:
                    pass
        
        state.runner_status = RunnerStatus.STOPPED
        state.twitter_running = False
        state.reddit_running = False
        state.completed_at = datetime.now().isoformat()
        cls._save_run_state(state)
        
        cls._stop_graph_updater(simulation_id, wait=False)

        logger.info(f"Simulation stopped: {simulation_id}")
        return state
    
    @classmethod
    def _read_actions_from_file(
        cls,
        file_path: str,
        default_platform: Optional[str] = None,
        platform_filter: Optional[str] = None,
        agent_id: Optional[int] = None,
        round_num: Optional[int] = None
    ) -> List[AgentAction]:
        """
        Read actions from a single action file

        Args:
            file_path: Action log file path
            default_platform: Default platform (used when action record has no platform field)
            platform_filter: Platform filter
            agent_id: Agent ID filter
            round_num: Round number filter
        """
        if not os.path.exists(file_path):
            return []
        
        actions = []
        
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                
                try:
                    data = json.loads(line)
                    
                    # Skip non-action records (e.g., simulation_start, round_start, round_end events)
                    if "event_type" in data:
                        continue
                    
                    # Skip records without agent_id (non-Agent actions)
                    if "agent_id" not in data:
                        continue
                    
                    # Get platform: prefer platform from record, otherwise use default
                    record_platform = data.get("platform") or default_platform or ""
                    
                    # Filter
                    if platform_filter and record_platform != platform_filter:
                        continue
                    if agent_id is not None and data.get("agent_id") != agent_id:
                        continue
                    if round_num is not None and data.get("round") != round_num:
                        continue
                    
                    actions.append(AgentAction(
                        round_num=data.get("round", 0),
                        timestamp=data.get("timestamp", ""),
                        platform=record_platform,
                        agent_id=data.get("agent_id", 0),
                        agent_name=data.get("agent_name", ""),
                        action_type=data.get("action_type", ""),
                        action_args=data.get("action_args", {}),
                        result=data.get("result"),
                        success=data.get("success", True),
                    ))
                    
                except json.JSONDecodeError:
                    continue
        
        return actions
    
    @classmethod
    def get_all_actions(
        cls,
        simulation_id: str,
        platform: Optional[str] = None,
        agent_id: Optional[int] = None,
        round_num: Optional[int] = None
    ) -> List[AgentAction]:
        """
        Get complete action history across all platforms (no pagination limit)

        Args:
            simulation_id: Simulation ID
            platform: Platform filter (twitter/reddit)
            agent_id: Agent filter
            round_num: Round filter

        Returns:
            Complete action list (sorted by timestamp, newest first)
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        actions = []
        
        # Read Twitter action file (auto-set platform to twitter based on file path)
        twitter_actions_log = os.path.join(sim_dir, "twitter", "actions.jsonl")
        if not platform or platform == "twitter":
            actions.extend(cls._read_actions_from_file(
                twitter_actions_log,
                default_platform="twitter",  # Auto-fill platform field
                platform_filter=platform,
                agent_id=agent_id, 
                round_num=round_num
            ))
        
        # Read Reddit action file (auto-set platform to reddit based on file path)
        reddit_actions_log = os.path.join(sim_dir, "reddit", "actions.jsonl")
        if not platform or platform == "reddit":
            actions.extend(cls._read_actions_from_file(
                reddit_actions_log,
                default_platform="reddit",  # Auto-fill platform field
                platform_filter=platform,
                agent_id=agent_id,
                round_num=round_num
            ))
        
        # If per-platform files don't exist, try reading old single-file format
        if not actions:
            actions_log = os.path.join(sim_dir, "actions.jsonl")
            actions = cls._read_actions_from_file(
                actions_log,
                default_platform=None,  # Old format files should have platform field
                platform_filter=platform,
                agent_id=agent_id,
                round_num=round_num
            )
        
        # Sort by timestamp (newest first)
        actions.sort(key=lambda x: x.timestamp, reverse=True)
        
        return actions
    
    @classmethod
    def get_actions(
        cls,
        simulation_id: str,
        limit: int = 100,
        offset: int = 0,
        platform: Optional[str] = None,
        agent_id: Optional[int] = None,
        round_num: Optional[int] = None
    ) -> List[AgentAction]:
        """
        Get action history (with pagination)

        Args:
            simulation_id: Simulation ID
            limit: Return count limit
            offset: Offset
            platform: Platform filter
            agent_id: Agent filter
            round_num: Round filter

        Returns:
            Action list
        """
        actions = cls.get_all_actions(
            simulation_id=simulation_id,
            platform=platform,
            agent_id=agent_id,
            round_num=round_num
        )
        
        # Paginate
        return actions[offset:offset + limit]
    
    @classmethod
    def get_timeline(
        cls,
        simulation_id: str,
        start_round: int = 0,
        end_round: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        Get simulation timeline (summarized by round)

        Args:
            simulation_id: Simulation ID
            start_round: Start round
            end_round: End round

        Returns:
            Per-round summary information
        """
        actions = cls.get_actions(simulation_id, limit=10000)
        
        # Group by round
        rounds: Dict[int, Dict[str, Any]] = {}
        
        for action in actions:
            round_num = action.round_num
            
            if round_num < start_round:
                continue
            if end_round is not None and round_num > end_round:
                continue
            
            if round_num not in rounds:
                rounds[round_num] = {
                    "round_num": round_num,
                    "twitter_actions": 0,
                    "reddit_actions": 0,
                    "active_agents": set(),
                    "action_types": {},
                    "first_action_time": action.timestamp,
                    "last_action_time": action.timestamp,
                }
            
            r = rounds[round_num]
            
            if action.platform == "twitter":
                r["twitter_actions"] += 1
            else:
                r["reddit_actions"] += 1
            
            r["active_agents"].add(action.agent_id)
            r["action_types"][action.action_type] = r["action_types"].get(action.action_type, 0) + 1
            r["last_action_time"] = action.timestamp
        
        # Convert to list
        result = []
        for round_num in sorted(rounds.keys()):
            r = rounds[round_num]
            result.append({
                "round_num": round_num,
                "twitter_actions": r["twitter_actions"],
                "reddit_actions": r["reddit_actions"],
                "total_actions": r["twitter_actions"] + r["reddit_actions"],
                "active_agents_count": len(r["active_agents"]),
                "active_agents": list(r["active_agents"]),
                "action_types": r["action_types"],
                "first_action_time": r["first_action_time"],
                "last_action_time": r["last_action_time"],
            })
        
        return result
    
    @classmethod
    def get_agent_stats(cls, simulation_id: str) -> List[Dict[str, Any]]:
        """
        Get statistics for each Agent

        Returns:
            Agent statistics list
        """
        actions = cls.get_actions(simulation_id, limit=10000)
        
        agent_stats: Dict[int, Dict[str, Any]] = {}
        
        for action in actions:
            agent_id = action.agent_id
            
            if agent_id not in agent_stats:
                agent_stats[agent_id] = {
                    "agent_id": agent_id,
                    "agent_name": action.agent_name,
                    "total_actions": 0,
                    "twitter_actions": 0,
                    "reddit_actions": 0,
                    "action_types": {},
                    "first_action_time": action.timestamp,
                    "last_action_time": action.timestamp,
                }
            
            stats = agent_stats[agent_id]
            stats["total_actions"] += 1
            
            if action.platform == "twitter":
                stats["twitter_actions"] += 1
            else:
                stats["reddit_actions"] += 1
            
            stats["action_types"][action.action_type] = stats["action_types"].get(action.action_type, 0) + 1
            stats["last_action_time"] = action.timestamp
        
        # Sort by total action count
        result = sorted(agent_stats.values(), key=lambda x: x["total_actions"], reverse=True)
        
        return result
    
    @classmethod
    def cleanup_simulation_logs(cls, simulation_id: str) -> Dict[str, Any]:
        """
        Clean up simulation run logs (for forcing a fresh restart)

        Will delete the following files:
        - run_state.json
        - twitter/actions.jsonl
        - reddit/actions.jsonl
        - simulation.log
        - stdout.log / stderr.log
        - twitter_simulation.db (simulation database)
        - reddit_simulation.db (simulation database)
        - env_status.json (environment status)

        Note: Will NOT delete config files (simulation_config.json) and profile files

        Args:
            simulation_id: Simulation ID

        Returns:
            Cleanup result info
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        
        if not os.path.exists(sim_dir):
            return {"success": True, "message": "Simulation directory does not exist, no cleanup needed"}

        # A live process (e.g. a finished run still serving interviews) holds the
        # DBs open and its monitor would recreate run_state.json: stop it first.
        cls._kill_live_process(simulation_id)
        
        cleaned_files = []
        errors = []
        
        # Files to delete (including database files)
        files_to_delete = [
            "run_state.json",
            "simulation.log",
            "stdout.log",
            "stderr.log",
            "twitter_simulation.db",  # Twitter platform database
            "reddit_simulation.db",   # Reddit platform database
            "env_status.json",        # Environment status file
        ]
        
        # Directories to clean (containing action logs)
        dirs_to_clean = ["twitter", "reddit"]
        
        # Delete files
        for filename in files_to_delete:
            file_path = os.path.join(sim_dir, filename)
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                    cleaned_files.append(filename)
                except Exception as e:
                    errors.append(f"Failed to delete {filename}: {str(e)}")

        # Clean up action logs in platform directories
        for dir_name in dirs_to_clean:
            dir_path = os.path.join(sim_dir, dir_name)
            if os.path.exists(dir_path):
                for log_name in ("actions.jsonl", "actions.prev.jsonl"):
                    actions_file = os.path.join(dir_path, log_name)
                    if os.path.exists(actions_file):
                        try:
                            os.remove(actions_file)
                            cleaned_files.append(f"{dir_name}/{log_name}")
                        except Exception as e:
                            errors.append(f"Failed to delete {dir_name}/{log_name}: {str(e)}")

        # Clean up in-memory run state
        if simulation_id in cls._run_states:
            del cls._run_states[simulation_id]
        
        logger.info(f"Simulation log cleanup complete: {simulation_id}, deleted files: {cleaned_files}")
        
        return {
            "success": len(errors) == 0,
            "cleaned_files": cleaned_files,
            "errors": errors if errors else None
        }
    
    # Flag to prevent duplicate cleanup
    _cleanup_done = False
    
    @classmethod
    def cleanup_all_simulations(cls):
        """
        Clean up all running simulation processes

        Called on server shutdown to ensure all child processes are terminated
        """
        # Prevent duplicate cleanup
        if cls._cleanup_done:
            return
        cls._cleanup_done = True
        cls._shutting_down = True
        
        # Check if there's anything to clean up (avoid printing useless logs for empty processes)
        has_processes = bool(cls._processes)
        has_updaters = bool(cls._graph_memory_enabled)
        
        if not has_processes and not has_updaters:
            return  # Nothing to clean up, return silently

        logger.info("Cleaning up all simulation processes...")
        
        # First stop all graph memory updaters (stop_all prints logs internally)
        try:
            ZepGraphMemoryManager.stop_all()
        except Exception as e:
            logger.error(f"Failed to stop graph memory updaters: {e}")
        cls._graph_memory_enabled.clear()

        # Copy dict to avoid modification during iteration
        processes = list(cls._processes.items())
        
        for simulation_id, process in processes:
            try:
                if process.poll() is None:  # Process still running
                    logger.info(f"Terminating simulation process: {simulation_id}, pid={process.pid}")
                    try:
                        cls._terminate_process(process, simulation_id, timeout=5)
                    except (ProcessLookupError, OSError):
                        try:
                            process.kill()
                            process.wait(timeout=3)
                        except Exception:
                            pass
                    
                # The signal handler may already have killed the child, so update
                # state whether or not it was still alive here -- but a run that
                # completed and was only serving interviews stays COMPLETED.
                state = cls.get_run_state(simulation_id)
                was_running = bool(state) and state.runner_status in (
                    RunnerStatus.STARTING, RunnerStatus.RUNNING,
                    RunnerStatus.PAUSED, RunnerStatus.STOPPING,
                )
                if not was_running:
                    continue
                state.runner_status = RunnerStatus.STOPPED
                state.twitter_running = False
                state.reddit_running = False
                state.completed_at = datetime.now().isoformat()
                state.error = "Server shutdown, simulation terminated"
                cls._save_run_state(state)
                    
                # Also mark state.json stopped
                try:
                    state_file = os.path.join(cls.RUN_STATE_DIR, simulation_id, "state.json")
                    if os.path.exists(state_file):
                        with open(state_file, 'r', encoding='utf-8') as f:
                            state_data = json.load(f)
                        state_data['status'] = 'stopped'
                        state_data['updated_at'] = datetime.now().isoformat()
                        atomic_write_json(state_file, state_data)
                        logger.info(f"Updated state.json status to stopped: {simulation_id}")
                except Exception as state_err:
                    logger.warning(f"Failed to update state.json: {simulation_id}, error={state_err}")
                        
            except Exception as e:
                logger.error(f"Failed to clean up process: {simulation_id}, error={e}")
        
        # Clean up file handles
        for simulation_id, file_handle in list(cls._stdout_files.items()):
            try:
                if file_handle:
                    file_handle.close()
            except Exception:
                pass
        cls._stdout_files.clear()
        
        for simulation_id, file_handle in list(cls._stderr_files.items()):
            try:
                if file_handle:
                    file_handle.close()
            except Exception:
                pass
        cls._stderr_files.clear()
        
        # Clean up in-memory state
        cls._processes.clear()
        cls._action_queues.clear()
        
        logger.info("Simulation process cleanup complete")
    
    @classmethod
    def register_cleanup(cls):
        """
        Register cleanup function

        Called at Flask app startup to ensure all simulation processes are cleaned up on server shutdown
        """
        global _cleanup_registered
        
        if _cleanup_registered:
            return
        
        # In Flask debug mode, only register cleanup in the reloader child process (the one actually running the app)
        # WERKZEUG_RUN_MAIN=true indicates the reloader child process
        # If not in debug mode, this env var doesn't exist, and registration is also needed
        is_reloader_process = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
        is_debug_mode = os.environ.get('FLASK_DEBUG') == '1' or os.environ.get('WERKZEUG_RUN_MAIN') is not None
        
        # In debug mode, only register in reloader child process; in non-debug mode, always register
        if is_debug_mode and not is_reloader_process:
            _cleanup_registered = True  # Mark as registered to prevent child process from trying again
            return
        
        # Save original signal handlers
        original_sigint = signal.getsignal(signal.SIGINT)
        original_sigterm = signal.getsignal(signal.SIGTERM)
        # SIGHUP only exists on Unix systems (macOS/Linux), not on Windows
        original_sighup = None
        has_sighup = hasattr(signal, 'SIGHUP')
        if has_sighup:
            original_sighup = signal.getsignal(signal.SIGHUP)
        
        def cleanup_handler(signum=None, frame=None):
            """Signal handler: signal the children, then defer to the original handler.

            Only non-blocking work happens here; the waits, state updates and
            Zep flushes run from the atexit hook (cleanup_all_simulations) once
            the server unwinds.
            """
            cls._signal_children()
            
            # Call original signal handler to let Flask exit normally
            if signum == signal.SIGINT and callable(original_sigint):
                original_sigint(signum, frame)
            elif signum == signal.SIGTERM and callable(original_sigterm):
                original_sigterm(signum, frame)
            elif has_sighup and signum == signal.SIGHUP:
                # SIGHUP: sent when terminal closes
                if callable(original_sighup):
                    original_sighup(signum, frame)
                else:
                    # Default behavior: normal exit
                    sys.exit(0)
            else:
                # If original handler is not callable (e.g., SIG_DFL), use default behavior
                raise KeyboardInterrupt
        
        # Register atexit handler (as fallback)
        atexit.register(cls.cleanup_all_simulations)
        
        # Register signal handlers (only in main thread)
        try:
            # SIGTERM: default signal for kill command
            signal.signal(signal.SIGTERM, cleanup_handler)
            # SIGINT: Ctrl+C
            signal.signal(signal.SIGINT, cleanup_handler)
            # SIGHUP: terminal close (Unix only)
            if has_sighup:
                signal.signal(signal.SIGHUP, cleanup_handler)
        except ValueError:
            # Not in main thread, can only use atexit
            logger.warning("Cannot register signal handlers (not in main thread), using atexit only")
        
        _cleanup_registered = True
    
    @classmethod
    def get_running_simulations(cls) -> List[str]:
        """
        Get list of all currently running simulation IDs
        """
        running = []
        for sim_id, process in list(cls._processes.items()):
            if process.poll() is None:
                running.append(sim_id)
        return running
    
    # ============== Interview Functionality ==============
    
    @classmethod
    def check_env_alive(cls, simulation_id: str) -> bool:
        """
        Check if simulation environment is alive (can receive Interview commands)

        Args:
            simulation_id: Simulation ID

        Returns:
            True if environment is alive, False if environment is closed
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        if not os.path.exists(sim_dir):
            return False

        ipc_client = SimulationIPCClient(sim_dir)
        return ipc_client.check_env_alive()

    @classmethod
    def get_env_status_detail(cls, simulation_id: str) -> Dict[str, Any]:
        """
        Get detailed status info of the simulation environment

        Args:
            simulation_id: Simulation ID

        Returns:
            Status detail dict containing status, twitter_available, reddit_available, timestamp
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        status_file = os.path.join(sim_dir, "env_status.json")
        
        default_status = {
            "status": "stopped",
            "twitter_available": False,
            "reddit_available": False,
            "timestamp": None
        }
        
        if not os.path.exists(status_file):
            return default_status
        
        try:
            with open(status_file, 'r', encoding='utf-8') as f:
                status = json.load(f)
            return {
                "status": status.get("status", "stopped"),
                "twitter_available": status.get("twitter_available", False),
                "reddit_available": status.get("reddit_available", False),
                "timestamp": status.get("timestamp")
            }
        except (json.JSONDecodeError, OSError):
            return default_status

    @classmethod
    def interview_agent(
        cls,
        simulation_id: str,
        agent_id: int,
        prompt: str,
        platform: str = None,
        timeout: float = 60.0
    ) -> Dict[str, Any]:
        """
        Interview a single Agent

        Args:
            simulation_id: Simulation ID
            agent_id: Agent ID
            prompt: Interview question
            platform: Specify platform (optional)
                - "twitter": Interview on Twitter platform only
                - "reddit": Interview on Reddit platform only
                - None: In dual-platform mode, interview on both platforms and return integrated result
            timeout: Timeout in seconds

        Returns:
            Interview result dict

        Raises:
            ValueError: Simulation does not exist or environment not running
            TimeoutError: Waiting for response timed out
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        if not os.path.exists(sim_dir):
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        ipc_client = SimulationIPCClient(sim_dir)

        if not ipc_client.check_env_alive():
            raise ValueError(f"Simulation environment not running or closed, cannot perform Interview: {simulation_id}")

        logger.info(f"Sending Interview command: simulation_id={simulation_id}, agent_id={agent_id}, platform={platform}")

        response = ipc_client.send_interview(
            agent_id=agent_id,
            prompt=prompt,
            platform=platform,
            timeout=timeout
        )

        if response.status.value == "completed":
            return {
                "success": True,
                "agent_id": agent_id,
                "prompt": prompt,
                "result": response.result,
                "timestamp": response.timestamp
            }
        else:
            return {
                "success": False,
                "agent_id": agent_id,
                "prompt": prompt,
                "error": response.error,
                "timestamp": response.timestamp
            }
    
    @classmethod
    def interview_agents_batch(
        cls,
        simulation_id: str,
        interviews: List[Dict[str, Any]],
        platform: str = None,
        timeout: float = 120.0
    ) -> Dict[str, Any]:
        """
        Batch interview multiple Agents

        Args:
            simulation_id: Simulation ID
            interviews: Interview list, each element contains {"agent_id": int, "prompt": str, "platform": str(optional)}
            platform: Default platform (optional, overridden by each interview item's platform)
                - "twitter": Default to Twitter platform only
                - "reddit": Default to Reddit platform only
                - None: In dual-platform mode, interview each Agent on both platforms
            timeout: Timeout in seconds

        Returns:
            Batch interview result dict

        Raises:
            ValueError: Simulation does not exist or environment not running
            TimeoutError: Waiting for response timed out
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        if not os.path.exists(sim_dir):
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        ipc_client = SimulationIPCClient(sim_dir)

        if not ipc_client.check_env_alive():
            raise ValueError(f"Simulation environment not running or closed, cannot perform Interview: {simulation_id}")

        logger.info(f"Sending batch Interview command: simulation_id={simulation_id}, count={len(interviews)}, platform={platform}")

        response = ipc_client.send_batch_interview(
            interviews=interviews,
            platform=platform,
            timeout=timeout
        )

        if response.status.value == "completed":
            return {
                "success": True,
                "interviews_count": len(interviews),
                "result": response.result,
                "timestamp": response.timestamp
            }
        else:
            return {
                "success": False,
                "interviews_count": len(interviews),
                "error": response.error,
                "timestamp": response.timestamp
            }
    
    @classmethod
    def interview_all_agents(
        cls,
        simulation_id: str,
        prompt: str,
        platform: str = None,
        timeout: float = 180.0
    ) -> Dict[str, Any]:
        """
        Interview all Agents (global interview)

        Interview all Agents in the simulation with the same question

        Args:
            simulation_id: Simulation ID
            prompt: Interview question (same question for all Agents)
            platform: Specify platform (optional)
                - "twitter": Interview on Twitter platform only
                - "reddit": Interview on Reddit platform only
                - None: In dual-platform mode, interview each Agent on both platforms
            timeout: Timeout in seconds

        Returns:
            Global interview result dict
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        if not os.path.exists(sim_dir):
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        # Get all Agent info from config file
        config_path = os.path.join(sim_dir, "simulation_config.json")
        if not os.path.exists(config_path):
            raise ValueError(f"Simulation config does not exist: {simulation_id}")

        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)

        agent_configs = config.get("agent_configs", [])
        if not agent_configs:
            raise ValueError(f"No Agents in simulation config: {simulation_id}")

        # Build batch interview list
        interviews = []
        for agent_config in agent_configs:
            agent_id = agent_config.get("agent_id")
            if agent_id is not None:
                interviews.append({
                    "agent_id": agent_id,
                    "prompt": prompt
                })

        logger.info(f"Sending global Interview command: simulation_id={simulation_id}, agent_count={len(interviews)}, platform={platform}")

        return cls.interview_agents_batch(
            simulation_id=simulation_id,
            interviews=interviews,
            platform=platform,
            timeout=timeout
        )
    
    @classmethod
    def close_simulation_env(
        cls,
        simulation_id: str,
        timeout: float = 30.0
    ) -> Dict[str, Any]:
        """
        Close simulation environment (not stop the simulation process)

        Send close environment command to the simulation for graceful exit from command-wait mode

        Args:
            simulation_id: Simulation ID
            timeout: Timeout in seconds

        Returns:
            Operation result dict
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        if not os.path.exists(sim_dir):
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        ipc_client = SimulationIPCClient(sim_dir)

        if not ipc_client.check_env_alive():
            return {
                "success": True,
                "message": "Environment already closed"
            }

        logger.info(f"Sending close environment command: simulation_id={simulation_id}")
        
        try:
            response = ipc_client.send_close_env(timeout=timeout)
            
            return {
                "success": response.status.value == "completed",
                "message": "Close environment command sent",
                "result": response.result,
                "timestamp": response.timestamp
            }
        except TimeoutError:
            # Timeout may be because the environment is shutting down
            return {
                "success": True,
                "message": "Close environment command sent (response timed out, environment may be shutting down)"
            }
    
    @classmethod
    def _get_interview_history_from_db(
        cls,
        db_path: str,
        platform_name: str,
        agent_id: Optional[int] = None,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Get Interview history from a single database"""
        import sqlite3
        
        if not os.path.exists(db_path):
            return []
        
        results = []
        
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            
            if agent_id is not None:
                cursor.execute("""
                    SELECT user_id, info, created_at
                    FROM trace
                    WHERE action = 'interview' AND user_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (agent_id, limit))
            else:
                cursor.execute("""
                    SELECT user_id, info, created_at
                    FROM trace
                    WHERE action = 'interview'
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (limit,))
            
            for user_id, info_json, created_at in cursor.fetchall():
                try:
                    info = json.loads(info_json) if info_json else {}
                except json.JSONDecodeError:
                    info = {"raw": info_json}
                
                results.append({
                    "agent_id": user_id,
                    "response": info.get("response", info),
                    "prompt": info.get("prompt", ""),
                    "timestamp": created_at,
                    "platform": platform_name
                })
            
            conn.close()
            
        except Exception as e:
            logger.error(f"Failed to read Interview history ({platform_name}): {e}")
        
        return results

    @classmethod
    def get_interview_history(
        cls,
        simulation_id: str,
        platform: str = None,
        agent_id: Optional[int] = None,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Get Interview history records (read from database)

        Args:
            simulation_id: Simulation ID
            platform: Platform type (reddit/twitter/None)
                - "reddit": Get Reddit platform history only
                - "twitter": Get Twitter platform history only
                - None: Get history from both platforms
            agent_id: Specific Agent ID (optional, get only this Agent's history)
            limit: Return count limit per platform

        Returns:
            Interview history record list
        """
        sim_dir = os.path.join(cls.RUN_STATE_DIR, simulation_id)
        
        results = []
        
        # Determine which platforms to query
        if platform in ("reddit", "twitter"):
            platforms = [platform]
        else:
            # When platform not specified, query both platforms
            platforms = ["twitter", "reddit"]
        
        for p in platforms:
            db_path = os.path.join(sim_dir, f"{p}_simulation.db")
            platform_results = cls._get_interview_history_from_db(
                db_path=db_path,
                platform_name=p,
                agent_id=agent_id,
                limit=limit
            )
            results.extend(platform_results)
        
        # Sort by time descending
        results.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        
        # If multiple platforms were queried, limit total count
        if len(platforms) > 1 and len(results) > limit:
            results = results[:limit]
        
        return results

