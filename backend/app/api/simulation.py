"""
Simulation-related API routes
Step2: Zep entity reading & filtering, OASIS simulation preparation & execution (fully automated)
"""

import os
import json
import threading
import uuid
from datetime import datetime
from flask import request, jsonify, send_file

from . import simulation_bp
from .errors import error_response, public_task_error
from ..config import Config
from ..services.zep_entity_reader import ZepEntityReader
from ..services.oasis_profile_generator import OasisProfileGenerator
from ..services.simulation_manager import SimulationManager, SimulationStatus
from ..services.simulation_runner import SimulationRunner
from ..utils.logger import get_logger
from ..utils import caps
from ..utils.identity import current_company, user_scoped
from ..utils.jobs import submit_job
from ..utils.ownership import cached, company_of_project, visible_only
from ..utils.atomic_io import atomic_write_json
from ..utils.validation import (
    InputError, parse_bool, parse_int, parse_platform, parse_string_list,
    query_int, require_text, QUERY_PLATFORMS, BODY_PLATFORMS,
)
from ..models.project import ProjectManager
from ..models.task import TaskManager, TaskStatus

logger = get_logger('mirofish.api.simulation')

# Upper bound for client-supplied interview timeouts. Without a cap, a request
# with timeout=86400 would pin a worker thread for a day.
MAX_INTERVIEW_TIMEOUT = 600  # 10 minutes

# Size caps for interview requests.
MAX_PROMPT_CHARS = 5000
MAX_BATCH_INTERVIEWS = 200

# Serializes "is a job already running for this simulation?" checks with the
# creation of the job, so double-clicks can't start duplicate work.
_job_start_lock = threading.Lock()


def _simulation_dir(simulation_id: str) -> str:
    """Path of a simulation's data directory (never creates it)."""
    return os.path.join(Config.OASIS_SIMULATION_DATA_DIR, simulation_id)


def _connect_readonly(db_path: str):
    """Open a simulation SQLite DB read-only (a read endpoint must never
    create or modify a database file)."""
    import sqlite3
    from pathlib import Path
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def _parse_agent_id(value, name: str = "agent_id") -> int:
    return parse_int(value, name, minimum=0, maximum=10_000_000)


def _clamp_timeout(value, default):
    """Coerce a client-supplied timeout to an int within [1, MAX_INTERVIEW_TIMEOUT]."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(v, MAX_INTERVIEW_TIMEOUT))


# Interview prompt optimization prefix
# Adding this prefix prevents the Agent from invoking tools and makes it reply directly with text
INTERVIEW_PROMPT_PREFIX = "Based on your persona, all past memories and actions, reply to me directly with text without invoking any tools: "


def optimize_interview_prompt(prompt: str) -> str:
    """
    Optimize Interview prompt by adding prefix to prevent Agent from invoking tools

    Args:
        prompt: Original prompt

    Returns:
        Optimized prompt
    """
    if not prompt:
        return prompt
    # Avoid adding prefix repeatedly
    if prompt.startswith(INTERVIEW_PROMPT_PREFIX):
        return prompt
    return f"{INTERVIEW_PROMPT_PREFIX}{prompt}"


# ============== Entity Reading Endpoints ==============

@simulation_bp.route('/entities/<graph_id>', methods=['GET'])
def get_graph_entities(graph_id: str):
    """
    Get all entities from the graph (filtered)

    Only returns nodes matching predefined entity types (nodes whose Labels are not just Entity)

    Query parameters:
        entity_types: Comma-separated list of entity types (optional, for further filtering)
        enrich: Whether to fetch related edge information (default true)
    """
    try:
        if not Config.ZEP_API_KEY:
            return jsonify({
                "success": False,
                "error": "ZEP_API_KEY not configured"
            }), 500

        entity_types_str = request.args.get('entity_types', '')
        entity_types = [t.strip() for t in entity_types_str.split(',') if t.strip()] if entity_types_str else None
        enrich = request.args.get('enrich', 'true').lower() == 'true'

        logger.info(f"Getting graph entities: graph_id={graph_id}, entity_types={entity_types}, enrich={enrich}")
        
        reader = ZepEntityReader()
        result = reader.filter_defined_entities(
            graph_id=graph_id,
            defined_entity_types=entity_types,
            enrich_with_edges=enrich
        )
        
        return jsonify({
            "success": True,
            "data": result.to_dict()
        })
        
    except Exception as e:
        return error_response(e, "Failed to get graph entities")


@simulation_bp.route('/entities/<graph_id>/<entity_uuid>', methods=['GET'])
def get_entity_detail(graph_id: str, entity_uuid: str):
    """Get detailed information for a single entity"""
    try:
        if not Config.ZEP_API_KEY:
            return jsonify({
                "success": False,
                "error": "ZEP_API_KEY not configured"
            }), 500
        
        reader = ZepEntityReader()
        entity = reader.get_entity_with_context(graph_id, entity_uuid)
        
        if not entity:
            return jsonify({
                "success": False,
                "error": f"Entity does not exist: {entity_uuid}"
            }), 404
        
        return jsonify({
            "success": True,
            "data": entity.to_dict()
        })
        
    except Exception as e:
        return error_response(e, "Failed to get entity details")


@simulation_bp.route('/entities/<graph_id>/by-type/<entity_type>', methods=['GET'])
def get_entities_by_type(graph_id: str, entity_type: str):
    """Get all entities of a specified type"""
    try:
        if not Config.ZEP_API_KEY:
            return jsonify({
                "success": False,
                "error": "ZEP_API_KEY not configured"
            }), 500
        
        enrich = request.args.get('enrich', 'true').lower() == 'true'
        
        reader = ZepEntityReader()
        entities = reader.get_entities_by_type(
            graph_id=graph_id,
            entity_type=entity_type,
            enrich_with_edges=enrich
        )
        
        return jsonify({
            "success": True,
            "data": {
                "entity_type": entity_type,
                "count": len(entities),
                "entities": [e.to_dict() for e in entities]
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get entities")


# ============== Simulation Management Endpoints ==============

@simulation_bp.route('/create', methods=['POST'])
def create_simulation():
    """
    Create a new simulation

    Note: Parameters like max_rounds are intelligently generated by LLM, no manual setup needed

    Request (JSON):
        {
            "project_id": "proj_xxxx",      // Required
            "graph_id": "mirofish_xxxx",    // Optional, fetched from project if not provided
            "enable_twitter": true,          // Optional, default true
            "enable_reddit": true            // Optional, default true
        }

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "project_id": "proj_xxxx",
                "graph_id": "mirofish_xxxx",
                "status": "created",
                "enable_twitter": true,
                "enable_reddit": true,
                "created_at": "2025-12-01T10:00:00"
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        project_id = data.get('project_id')
        if not project_id:
            return jsonify({
                "success": False,
                "error": "Please provide project_id"
            }), 400
        
        project = ProjectManager.get_project(project_id)
        if not project:
            return jsonify({
                "success": False,
                "error": f"Project does not exist: {project_id}"
            }), 404
        
        graph_id = project.graph_id
        if not graph_id:
            return jsonify({
                "success": False,
                "error": "Project has not built a graph yet, please call /api/graph/build first"
            }), 400
        
        # A client-supplied graph_id is only accepted if it is this project's
        # graph; otherwise a simulation could be pointed at any other graph.
        requested_graph_id = data.get('graph_id')
        if requested_graph_id and requested_graph_id != graph_id:
            return jsonify({
                "success": False,
                "error": "graph_id does not belong to this project"
            }), 400

        enable_twitter = parse_bool(data.get('enable_twitter'), 'enable_twitter', default=True)
        enable_reddit = parse_bool(data.get('enable_reddit'), 'enable_reddit', default=True)
        if not (enable_twitter or enable_reddit):
            raise InputError("At least one of enable_twitter / enable_reddit must be true")

        manager = SimulationManager()
        state = manager.create_simulation(
            project_id=project_id,
            graph_id=graph_id,
            enable_twitter=enable_twitter,
            enable_reddit=enable_reddit,
            company_id=current_company(),
        )
        
        return jsonify({
            "success": True,
            "data": state.to_dict()
        })
        
    except Exception as e:
        return error_response(e, "Failed to create simulation")


def _check_simulation_prepared(simulation_id: str) -> tuple:
    """
    Check if simulation preparation is complete

    Conditions checked:
    1. state.json exists and status is "ready"
    2. Required files exist: reddit_profiles.json, twitter_profiles.csv, simulation_config.json

    Note: Run scripts (run_*.py) remain in backend/scripts/ directory, no longer copied to simulation directory

    Args:
        simulation_id: Simulation ID

    Returns:
        (is_prepared: bool, info: dict)
    """
    simulation_dir = _simulation_dir(simulation_id)
    
    # Check if directory exists
    if not os.path.exists(simulation_dir):
        return False, {"reason": "Simulation directory does not exist"}

    # Required files list (excludes scripts, which are in backend/scripts/)
    required_files = [
        "state.json",
        "simulation_config.json",
        "reddit_profiles.json",
        "twitter_profiles.csv"
    ]
    
    # Check if files exist
    existing_files = []
    missing_files = []
    for f in required_files:
        file_path = os.path.join(simulation_dir, f)
        if os.path.exists(file_path):
            existing_files.append(f)
        else:
            missing_files.append(f)

    if missing_files:
        return False, {
            "reason": "Missing required files",
            "missing_files": missing_files,
            "existing_files": existing_files
        }
    
    # Check status in state.json
    state_file = os.path.join(simulation_dir, "state.json")
    try:
        with open(state_file, 'r', encoding='utf-8') as f:
            state_data = json.load(f)
        
        status = state_data.get("status", "")
        config_generated = state_data.get("config_generated", False)
        
        # Detailed log
        logger.debug(f"Checking simulation preparation status: {simulation_id}, status={status}, config_generated={config_generated}")

        # If config_generated=True and files exist, consider preparation complete
        # The following statuses indicate preparation is complete:
        # - ready: preparation complete, ready to run
        # - preparing: if config_generated=True it means already complete
        # - running: currently running, preparation was completed long ago
        # - completed: run completed, preparation was completed long ago
        # - stopped: stopped, preparation was completed long ago
        # - failed: run failed (but preparation was complete)
        prepared_statuses = ["ready", "preparing", "running", "completed", "stopped", "failed"]
        if status in prepared_statuses and config_generated:
            # Get file statistics
            profiles_file = os.path.join(simulation_dir, "reddit_profiles.json")
            
            profiles_count = 0
            if os.path.exists(profiles_file):
                with open(profiles_file, 'r', encoding='utf-8') as f:
                    profiles_data = json.load(f)
                    profiles_count = len(profiles_data) if isinstance(profiles_data, list) else 0
            
            # If status is preparing but files are complete, auto-update status to ready
            if status == "preparing":
                try:
                    state_data["status"] = "ready"
                    state_data["updated_at"] = datetime.now().isoformat()
                    # Atomic: pollers read state.json concurrently.
                    atomic_write_json(state_file, state_data, create_dirs=False)
                    logger.info(f"Auto-updated simulation status: {simulation_id} preparing -> ready")
                    status = "ready"
                except Exception as e:
                    logger.warning(f"Failed to auto-update status: {e}")
            
            logger.info(f"Simulation {simulation_id} check result: preparation complete (status={status}, config_generated={config_generated})")
            return True, {
                "status": status,
                "entities_count": state_data.get("entities_count", 0),
                "profiles_count": profiles_count,
                "entity_types": state_data.get("entity_types", []),
                "config_generated": config_generated,
                "created_at": state_data.get("created_at"),
                "updated_at": state_data.get("updated_at"),
                "existing_files": existing_files
            }
        else:
            logger.warning(f"Simulation {simulation_id} check result: preparation incomplete (status={status}, config_generated={config_generated})")
            return False, {
                "reason": f"Status not in prepared list or config_generated is false: status={status}, config_generated={config_generated}",
                "status": status,
                "config_generated": config_generated
            }
            
    except Exception as e:
        logger.warning(f"Failed to read state file for {simulation_id}: {e}")
        return False, {"reason": "Failed to read state file"}


@simulation_bp.route('/prepare', methods=['POST'])
def prepare_simulation():
    """
    Prepare simulation environment (async task, LLM intelligently generates all parameters)

    This is a time-consuming operation. The endpoint returns task_id immediately.
    Use GET /api/simulation/prepare/status to query progress.

    Features:
    - Auto-detects completed preparation to avoid redundant generation
    - If already prepared, returns existing results directly
    - Supports forced regeneration (force_regenerate=true)

    Steps:
    1. Check if preparation is already complete
    2. Read and filter entities from Zep graph
    3. Generate OASIS Agent Profile for each entity (with retry mechanism)
    4. LLM intelligently generates simulation config (with retry mechanism)
    5. Save config files and preset scripts

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",                   // Required, simulation ID
            "entity_types": ["Student", "PublicFigure"],  // Optional, specify entity types
            "use_llm_for_profiles": true,                 // Optional, use LLM to generate profiles
            "parallel_profile_count": 5,                  // Optional, parallel profile generation count, default 5
            "force_regenerate": false                     // Optional, force regeneration, default false
        }

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "task_id": "task_xxxx",           // Returned for new tasks
                "status": "preparing|ready",
                "message": "Preparation task started|Preparation already complete",
                "already_prepared": true|false    // Whether preparation is complete
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400
        
        # Validate client parameters up front
        force_regenerate = parse_bool(data.get('force_regenerate'), 'force_regenerate')
        entity_types_list = parse_string_list(data.get('entity_types'), 'entity_types')
        use_llm_for_profiles = parse_bool(data.get('use_llm_for_profiles'), 'use_llm_for_profiles', default=True)
        # Each unit is one concurrent LLM call, so this is capped server-side.
        parallel_profile_count = parse_int(
            data.get('parallel_profile_count'), 'parallel_profile_count',
            default=5, minimum=1, maximum=Config.MAX_PARALLEL_PROFILE_COUNT
        )

        manager = SimulationManager()
        state = manager.get_simulation(simulation_id)
        
        if not state:
            return jsonify({
                "success": False,
                "error": f"Simulation does not exist: {simulation_id}"
            }), 404
        
        logger.info(f"Processing /prepare request: simulation_id={simulation_id}, force_regenerate={force_regenerate}")

        # Check if preparation is already complete (avoid redundant generation)
        if not force_regenerate:
            logger.debug(f"Checking if simulation {simulation_id} is already prepared...")
            is_prepared, prepare_info = _check_simulation_prepared(simulation_id)
            logger.debug(f"Check result: is_prepared={is_prepared}, prepare_info={prepare_info}")
            if is_prepared:
                logger.info(f"Simulation {simulation_id} already prepared, skipping redundant generation")
                return jsonify({
                    "success": True,
                    "data": {
                        "simulation_id": simulation_id,
                        "status": "ready",
                        "message": "Preparation already complete, no need to regenerate",
                        "already_prepared": True,
                        "prepare_info": prepare_info
                    }
                })
            else:
                logger.info(f"Simulation {simulation_id} not yet prepared, starting preparation task")

        # Get necessary information from project
        project = ProjectManager.get_project(state.project_id)
        if not project:
            return jsonify({
                "success": False,
                "error": f"Project does not exist: {state.project_id}"
            }), 404
        
        # Get simulation requirements
        simulation_requirement = project.simulation_requirement or ""
        if not simulation_requirement:
            return jsonify({
                "success": False,
                "error": "Project is missing simulation requirement description (simulation_requirement)"
            }), 400
        
        # Get document text
        document_text = ProjectManager.get_extracted_text(state.project_id) or ""
        
        # Don't start a second preparation while one is still running (e.g. a
        # double-click or a client retry): hand back the running task instead.
        task_manager = TaskManager()
        with _job_start_lock:
            active = task_manager.find_active_task("simulation_prepare", simulation_id=simulation_id)
            if active is None:
                task_id = task_manager.create_task(
                    task_type="simulation_prepare",
                    metadata={
                        "simulation_id": simulation_id,
                        "project_id": state.project_id
                    }
                )
        if active is not None:
            return jsonify({
                "success": True,
                "data": {
                    "simulation_id": simulation_id,
                    "task_id": active.task_id,
                    "status": "preparing",
                    "message": "Preparation is already in progress",
                    "already_prepared": False,
                    "already_running": True,
                    "expected_entities_count": state.entities_count,
                    "entity_types": state.entity_types
                }
            })
        
        # A prepare task will run: count it. If the limit is reached, release the
        # task so a later /prepare isn't blocked by it.
        charge = None
        try:
            charge = caps.charge_stage(state.project_id, 'prepare')
            caps.remember_charge(task_id, charge)
        except BaseException:
            caps.refund(charge)
            task_manager.fail_task(task_id, "Failed to start preparation")
            raise

        # ========== Synchronously get entity count (before starting background task) ==========
        # This allows frontend to get the expected total Agent count immediately after calling prepare
        try:
            logger.info(f"Synchronously getting entity count: graph_id={state.graph_id}")
            reader = ZepEntityReader()
            # Quick entity read (no edge info needed, just count)
            filtered_preview = reader.filter_defined_entities(
                graph_id=state.graph_id,
                defined_entity_types=entity_types_list,
                enrich_with_edges=False  # Skip edge info for speed
            )
            # Save entity count to state (for frontend to fetch immediately)
            state.entities_count = filtered_preview.filtered_count
            state.entity_types = list(filtered_preview.entity_types)
            logger.info(f"Expected entity count: {filtered_preview.filtered_count}, types: {filtered_preview.entity_types}")
        except Exception as e:
            logger.warning(f"Failed to synchronously get entity count (will retry in background task): {e}")
            # Failure doesn't affect subsequent flow, background task will retry

        # Update simulation state (includes pre-fetched entity count)
        state.status = SimulationStatus.PREPARING
        try:
            manager.save_simulation_state(state)
        except Exception:
            # Don't leave a pending task that would block every later /prepare.
            caps.refund(charge)
            task_manager.fail_task(task_id, "Failed to start preparation")
            raise
        
        # Define background task
        def run_prepare():
            try:
                task_manager.update_task(
                    task_id,
                    status=TaskStatus.PROCESSING,
                    progress=0,
                    message="Starting simulation environment preparation..."
                )
                
                # Prepare simulation (with progress callback)
                # Store stage progress details
                stage_details = {}
                
                def progress_callback(stage, progress, message, **kwargs):
                    # Calculate overall progress
                    stage_weights = {
                        "reading": (0, 20),           # 0-20%
                        "generating_profiles": (20, 70),  # 20-70%
                        "generating_config": (70, 90),    # 70-90%
                        "copying_scripts": (90, 100)       # 90-100%
                    }
                    
                    start, end = stage_weights.get(stage, (0, 100))
                    current_progress = int(start + (end - start) * progress / 100)
                    
                    # Build detailed progress info
                    stage_names = {
                        "reading": "Reading graph entities",
                        "generating_profiles": "Generating agent profiles",
                        "generating_config": "Generating simulation config",
                        "copying_scripts": "Preparing simulation scripts"
                    }
                    
                    stage_index = list(stage_weights.keys()).index(stage) + 1 if stage in stage_weights else 1
                    total_stages = len(stage_weights)
                    
                    # Update stage details
                    stage_details[stage] = {
                        "stage_name": stage_names.get(stage, stage),
                        "stage_progress": progress,
                        "current": kwargs.get("current", 0),
                        "total": kwargs.get("total", 0),
                        "item_name": kwargs.get("item_name", "")
                    }
                    
                    # Build detailed progress info
                    detail = stage_details[stage]
                    progress_detail_data = {
                        "current_stage": stage,
                        "current_stage_name": stage_names.get(stage, stage),
                        "stage_index": stage_index,
                        "total_stages": total_stages,
                        "stage_progress": progress,
                        "current_item": detail["current"],
                        "total_items": detail["total"],
                        "item_description": message
                    }
                    
                    # Build concise message
                    if detail["total"] > 0:
                        detailed_message = (
                            f"[{stage_index}/{total_stages}] {stage_names.get(stage, stage)}: "
                            f"{detail['current']}/{detail['total']} - {message}"
                        )
                    else:
                        detailed_message = f"[{stage_index}/{total_stages}] {stage_names.get(stage, stage)}: {message}"
                    
                    task_manager.update_task(
                        task_id,
                        progress=current_progress,
                        message=detailed_message,
                        progress_detail=progress_detail_data
                    )
                
                result_state = manager.prepare_simulation(
                    simulation_id=simulation_id,
                    simulation_requirement=simulation_requirement,
                    document_text=document_text,
                    defined_entity_types=entity_types_list,
                    use_llm_for_profiles=use_llm_for_profiles,
                    progress_callback=progress_callback,
                    parallel_profile_count=parallel_profile_count
                )
                
                # Task completed
                if charge is not None and result_state.status == SimulationStatus.FAILED:
                    # e.g. the graph has no matching entities: nothing was prepared.
                    caps.refund(charge)
                    task_manager.fail_task(task_id, result_state.error or "Failed to prepare simulation")
                    return

                task_manager.complete_task(
                    task_id,
                    result=result_state.to_simple_dict()
                )
                
            except Exception as e:
                # Give the run back first: recording the failure may fail too.
                caps.refund(charge)
                error = public_task_error(e, "Failed to prepare simulation")
                task_manager.fail_task(task_id, error)

                # Update simulation status to failed
                state = manager.get_simulation(simulation_id)
                if state:
                    state.status = SimulationStatus.FAILED
                    state.error = error
                    manager.save_simulation_state(state)
        
        # Submit to the shared bounded job pool
        try:
            submit_job(run_prepare)
        except BaseException:
            caps.refund(charge)
            task_manager.fail_task(task_id, "Failed to start preparation")
            raise
        
        return jsonify({
            "success": True,
            "data": {
                "simulation_id": simulation_id,
                "task_id": task_id,
                "status": "preparing",
                "message": "Preparation task started, query progress via /api/simulation/prepare/status",
                "already_prepared": False,
                "expected_entities_count": state.entities_count,  # Expected total Agent count
                "entity_types": state.entity_types  # Entity type list
            }
        })
        
    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 404
        
    except Exception as e:
        return error_response(e, "Failed to start preparation task")


@simulation_bp.route('/prepare/status', methods=['POST'])
def get_prepare_status():
    """
    Query preparation task progress

    Supports two query methods:
    1. Query ongoing task progress via task_id
    2. Check if preparation is already complete via simulation_id

    Request (JSON):
        {
            "task_id": "task_xxxx",          // Optional, task_id returned by prepare
            "simulation_id": "sim_xxxx"      // Optional, simulation ID (to check completed preparation)
        }

    Response:
        {
            "success": true,
            "data": {
                "task_id": "task_xxxx",
                "status": "processing|completed|ready",
                "progress": 45,
                "message": "...",
                "already_prepared": true|false,  // Whether preparation is complete
                "prepare_info": {...}            // Detailed info when preparation is complete
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        task_id = data.get('task_id')
        simulation_id = data.get('simulation_id')
        
        # If simulation_id is provided, first check if preparation is complete
        if simulation_id:
            is_prepared, prepare_info = _check_simulation_prepared(simulation_id)
            if is_prepared:
                return jsonify({
                    "success": True,
                    "data": {
                        "simulation_id": simulation_id,
                        "status": "ready",
                        "progress": 100,
                        "message": "Preparation already complete",
                        "already_prepared": True,
                        "prepare_info": prepare_info
                    }
                })
        
        # If no task_id, return error
        if not task_id:
            if simulation_id:
                # Has simulation_id but preparation not complete
                return jsonify({
                    "success": True,
                    "data": {
                        "simulation_id": simulation_id,
                        "status": "not_started",
                        "progress": 0,
                        "message": "Preparation not started yet, please call /api/simulation/prepare to begin",
                        "already_prepared": False
                    }
                })
            return jsonify({
                "success": False,
                "error": "Please provide task_id or simulation_id"
            }), 400
        
        task_manager = TaskManager()
        task = task_manager.get_task(task_id)
        
        if not task:
            # Task doesn't exist, but if simulation_id is provided, check if preparation is complete
            if simulation_id:
                is_prepared, prepare_info = _check_simulation_prepared(simulation_id)
                if is_prepared:
                    return jsonify({
                        "success": True,
                        "data": {
                            "simulation_id": simulation_id,
                            "task_id": task_id,
                            "status": "ready",
                            "progress": 100,
                            "message": "Task completed (preparation already exists)",
                            "already_prepared": True,
                            "prepare_info": prepare_info
                        }
                    })
            
            return jsonify({
                "success": False,
                "error": f"Task does not exist: {task_id}"
            }), 404
        
        task_dict = task.to_dict()
        task_dict["already_prepared"] = False
        
        return jsonify({
            "success": True,
            "data": task_dict
        })
        
    except Exception as e:
        return error_response(e, "Failed to query task status")


@simulation_bp.route('/<simulation_id>', methods=['GET'])
def get_simulation(simulation_id: str):
    """Get simulation status"""
    try:
        manager = SimulationManager()
        state = manager.get_simulation(simulation_id)
        
        if not state:
            return jsonify({
                "success": False,
                "error": f"Simulation does not exist: {simulation_id}"
            }), 404
        
        result = state.to_dict()
        
        # If simulation is ready, attach run instructions
        if state.status == SimulationStatus.READY:
            result["run_instructions"] = manager.get_run_instructions(simulation_id)
        
        return jsonify({
            "success": True,
            "data": result
        })
        
    except Exception as e:
        return error_response(e, "Failed to get simulation status")


def _sim_owner():
    """Owner lookup for a simulation state: the company of its project."""
    owner_of_project = cached(company_of_project)
    return lambda state: owner_of_project(state.project_id)


@simulation_bp.route('/list', methods=['GET'])
def list_simulations():
    """
    List all simulations

    Query parameters:
        project_id: Filter by project ID (optional)
    """
    try:
        project_id = request.args.get('project_id')
        
        manager = SimulationManager()
        simulations = manager.list_simulations(project_id=project_id)
        simulations = visible_only(simulations, _sim_owner())
        
        return jsonify({
            "success": True,
            "data": [s.to_dict() for s in simulations],
            "count": len(simulations)
        })
        
    except Exception as e:
        return error_response(e, "Failed to list simulations")


def _latest_report_ids_by_simulation() -> dict:
    """
    Map simulation_id -> most recent report_id, scanning the reports directory
    once (each report's meta.json is read a single time).
    """
    reports_dir = Config.REPORTS_DIR
    latest = {}
    if not os.path.isdir(reports_dir):
        return {}

    for report_folder in os.listdir(reports_dir):
        meta_file = os.path.join(reports_dir, report_folder, "meta.json")
        if not os.path.isfile(meta_file):
            continue
        try:
            with open(meta_file, 'r', encoding='utf-8') as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue

        simulation_id = meta.get("simulation_id")
        report_id = meta.get("report_id")
        if not simulation_id or not report_id:
            continue
        created_at = meta.get("created_at", "")
        current = latest.get(simulation_id)
        if current is None or created_at > current[0]:
            latest[simulation_id] = (created_at, report_id)

    return {sim_id: report_id for sim_id, (_, report_id) in latest.items()}


@simulation_bp.route('/history', methods=['GET'])
def get_simulation_history():
    """
    Get historical simulation list (with project details)

    Used for homepage historical project display, returns simulation list with rich info like project name, description, etc.

    Query parameters:
        limit: Return count limit (default 20)

    Response:
        {
            "success": true,
            "data": [
                {
                    "simulation_id": "sim_xxxx",
                    "project_id": "proj_xxxx",
                    "project_name": "Campaign Analysis",
                    "simulation_requirement": "If company launches...",
                    "status": "completed",
                    "entities_count": 68,
                    "profiles_count": 68,
                    "entity_types": ["Student", "Professor", ...],
                    "created_at": "2024-12-10",
                    "updated_at": "2024-12-10",
                    "total_rounds": 120,
                    "current_round": 120,
                    "report_id": "report_xxxx"
                },
                ...
            ],
            "count": 7
        }
    """
    try:
        limit = query_int('limit', default=20, minimum=1, maximum=200)
        
        manager = SimulationManager()
        simulations = visible_only(manager.list_simulations(), _sim_owner())
        # Newest first, so the limit keeps the most recent simulations
        simulations.sort(key=lambda s: s.created_at or "", reverse=True)
        simulations = simulations[:limit]
        report_ids = _latest_report_ids_by_simulation()
        
        # Enrich simulation data, read only from Simulation files
        enriched_simulations = []
        for sim in simulations:
            sim_dict = sim.to_dict()
            
            # Get simulation config info (read simulation_requirement from simulation_config.json)
            config = manager.get_simulation_config(sim.simulation_id)
            if config:
                sim_dict["simulation_requirement"] = config.get("simulation_requirement", "")
                time_config = config.get("time_config", {})
                sim_dict["total_simulation_hours"] = time_config.get("total_simulation_hours", 0)
                # Recommended rounds (fallback value)
                recommended_rounds = int(
                    time_config.get("total_simulation_hours", 0) * 60 / 
                    max(time_config.get("minutes_per_round", 60), 1)
                )
            else:
                sim_dict["simulation_requirement"] = ""
                sim_dict["total_simulation_hours"] = 0
                recommended_rounds = 0
            
            # Get run state (read user-set actual rounds from run_state.json)
            run_state = SimulationRunner.get_run_state(sim.simulation_id)
            if run_state:
                sim_dict["current_round"] = run_state.current_round
                sim_dict["runner_status"] = run_state.runner_status.value
                # Use user-set total_rounds, fall back to recommended rounds if not set
                sim_dict["total_rounds"] = run_state.total_rounds if run_state.total_rounds > 0 else recommended_rounds
            else:
                sim_dict["current_round"] = 0
                sim_dict["runner_status"] = "idle"
                sim_dict["total_rounds"] = recommended_rounds
            
            # Get associated project file list (up to 3)
            project = ProjectManager.get_project(sim.project_id)
            if project and hasattr(project, 'files') and project.files:
                sim_dict["files"] = [
                    {"filename": f.get("filename", "Unknown file")}
                    for f in project.files[:3]
                ]
            else:
                sim_dict["files"] = []
            
            # Associated report_id (the most recent report for this simulation)
            sim_dict["report_id"] = report_ids.get(sim.simulation_id)
            
            # Format date
            sim_dict["created_date"] = (sim_dict.get("created_at") or "")[:10]
            
            enriched_simulations.append(sim_dict)
        
        return jsonify({
            "success": True,
            "data": enriched_simulations,
            "count": len(enriched_simulations)
        })
        
    except Exception as e:
        return error_response(e, "Failed to get simulation history")


@simulation_bp.route('/<simulation_id>/profiles', methods=['GET'])
def get_simulation_profiles(simulation_id: str):
    """
    Get simulation Agent Profiles

    Query parameters:
        platform: Platform type (reddit/twitter, default reddit)
    """
    try:
        platform = parse_platform(request.args.get('platform'), QUERY_PLATFORMS, default='reddit')
        
        manager = SimulationManager()
        profiles = manager.get_profiles(simulation_id, platform=platform)
        
        return jsonify({
            "success": True,
            "data": {
                "platform": platform,
                "count": len(profiles),
                "profiles": profiles
            }
        })
        
    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 404
        
    except Exception as e:
        return error_response(e, "Failed to get profiles")


@simulation_bp.route('/<simulation_id>/profiles/realtime', methods=['GET'])
def get_simulation_profiles_realtime(simulation_id: str):
    """
    Get simulation Agent Profiles in real-time (for viewing progress during generation)

    Differences from /profiles endpoint:
    - Reads files directly, bypassing SimulationManager
    - Suitable for real-time viewing during generation
    - Returns additional metadata (file modification time, whether generating, etc.)

    Query parameters:
        platform: Platform type (reddit/twitter, default reddit)

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "platform": "reddit",
                "count": 15,
                "total_expected": 93,  // Expected total (if available)
                "is_generating": true,  // Whether generation is in progress
                "file_exists": true,
                "file_modified_at": "2025-12-04T18:20:00",
                "profiles": [...]
            }
        }
    """
    import csv
    
    try:
        platform = parse_platform(request.args.get('platform'), QUERY_PLATFORMS, default='reddit')
        
        # Get simulation directory
        sim_dir = _simulation_dir(simulation_id)

        if not os.path.exists(sim_dir):
            return jsonify({
                "success": False,
                "error": f"Simulation does not exist: {simulation_id}"
            }), 404

        # Determine file path
        if platform == "reddit":
            profiles_file = os.path.join(sim_dir, "reddit_profiles.json")
        else:
            profiles_file = os.path.join(sim_dir, "twitter_profiles.csv")
        
        # Check if file exists
        file_exists = os.path.exists(profiles_file)
        profiles = []
        file_modified_at = None

        if file_exists:
            # Get file modification time
            file_stat = os.stat(profiles_file)
            file_modified_at = datetime.fromtimestamp(file_stat.st_mtime).isoformat()
            
            try:
                if platform == "reddit":
                    with open(profiles_file, 'r', encoding='utf-8') as f:
                        profiles = json.load(f)
                else:
                    with open(profiles_file, 'r', encoding='utf-8') as f:
                        reader = csv.DictReader(f)
                        profiles = list(reader)
            except (json.JSONDecodeError, Exception) as e:
                logger.warning(f"Failed to read profiles file (may be in progress of writing): {e}")
                profiles = []
        
        # Check if generation is in progress (determined via state.json)
        is_generating = False
        total_expected = None

        state_file = os.path.join(sim_dir, "state.json")
        if os.path.exists(state_file):
            try:
                with open(state_file, 'r', encoding='utf-8') as f:
                    state_data = json.load(f)
                    status = state_data.get("status", "")
                    is_generating = status == "preparing"
                    total_expected = state_data.get("entities_count")
            except Exception:
                pass
        
        return jsonify({
            "success": True,
            "data": {
                "simulation_id": simulation_id,
                "platform": platform,
                "count": len(profiles),
                "total_expected": total_expected,
                "is_generating": is_generating,
                "file_exists": file_exists,
                "file_modified_at": file_modified_at,
                "profiles": profiles
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get real-time profiles")


@simulation_bp.route('/<simulation_id>/config/realtime', methods=['GET'])
def get_simulation_config_realtime(simulation_id: str):
    """
    Get simulation config in real-time (for viewing progress during generation)

    Differences from /config endpoint:
    - Reads files directly, bypassing SimulationManager
    - Suitable for real-time viewing during generation
    - Returns additional metadata (file modification time, whether generating, etc.)
    - Can return partial info even if config generation is not yet complete

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "file_exists": true,
                "file_modified_at": "2025-12-04T18:20:00",
                "is_generating": true,  // Whether generation is in progress
                "generation_stage": "generating_config",  // Current generation stage
                "config": {...}  // Config content (if exists)
            }
        }
    """
    try:
        # Get simulation directory
        sim_dir = _simulation_dir(simulation_id)

        if not os.path.exists(sim_dir):
            return jsonify({
                "success": False,
                "error": f"Simulation does not exist: {simulation_id}"
            }), 404

        # Config file path
        config_file = os.path.join(sim_dir, "simulation_config.json")
        
        # Check if file exists
        file_exists = os.path.exists(config_file)
        config = None
        file_modified_at = None
        
        if file_exists:
            # Get file modification time
            file_stat = os.stat(config_file)
            file_modified_at = datetime.fromtimestamp(file_stat.st_mtime).isoformat()
            
            try:
                with open(config_file, 'r', encoding='utf-8') as f:
                    config = json.load(f)
            except (json.JSONDecodeError, Exception) as e:
                logger.warning(f"Failed to read config file (may be in progress of writing): {e}")
                config = None
        
        # Check if generation is in progress (determined via state.json)
        is_generating = False
        generation_stage = None
        config_generated = False
        
        state_file = os.path.join(sim_dir, "state.json")
        if os.path.exists(state_file):
            try:
                with open(state_file, 'r', encoding='utf-8') as f:
                    state_data = json.load(f)
                    status = state_data.get("status", "")
                    is_generating = status == "preparing"
                    config_generated = state_data.get("config_generated", False)
                    
                    # Determine current stage
                    if is_generating:
                        if state_data.get("profiles_generated", False):
                            generation_stage = "generating_config"
                        else:
                            generation_stage = "generating_profiles"
                    elif status == "ready":
                        generation_stage = "completed"
            except Exception:
                pass
        
        # Build response data
        response_data = {
            "simulation_id": simulation_id,
            "file_exists": file_exists,
            "file_modified_at": file_modified_at,
            "is_generating": is_generating,
            "generation_stage": generation_stage,
            "config_generated": config_generated,
            "config": config
        }
        
        # If config exists, extract some key statistics
        if config:
            response_data["summary"] = {
                "total_agents": len(config.get("agent_configs", [])),
                "simulation_hours": config.get("time_config", {}).get("total_simulation_hours"),
                "initial_posts_count": len(config.get("event_config", {}).get("initial_posts", [])),
                "hot_topics_count": len(config.get("event_config", {}).get("hot_topics", [])),
                "has_twitter_config": "twitter_config" in config,
                "has_reddit_config": "reddit_config" in config,
                "generated_at": config.get("generated_at"),
                "llm_model": config.get("llm_model")
            }
        
        return jsonify({
            "success": True,
            "data": response_data
        })
        
    except Exception as e:
        return error_response(e, "Failed to get real-time config")


@simulation_bp.route('/<simulation_id>/config', methods=['GET'])
def get_simulation_config(simulation_id: str):
    """
    Get simulation config (complete config intelligently generated by LLM)

    Returns:
        - time_config: Time configuration (simulation duration, rounds, peak/off-peak hours)
        - agent_configs: Activity configuration for each Agent (activity level, posting frequency, stance, etc.)
        - event_config: Event configuration (initial posts, hot topics)
        - platform_configs: Platform configuration
        - generation_reasoning: LLM's configuration reasoning explanation
    """
    try:
        manager = SimulationManager()
        config = manager.get_simulation_config(simulation_id)
        
        if not config:
            return jsonify({
                "success": False,
                "error": "Simulation config does not exist, please call /prepare endpoint first"
            }), 404
        
        return jsonify({
            "success": True,
            "data": config
        })
        
    except Exception as e:
        return error_response(e, "Failed to get config")


@simulation_bp.route('/<simulation_id>/config/download', methods=['GET'])
def download_simulation_config(simulation_id: str):
    """Download simulation config file"""
    try:
        config_path = os.path.join(_simulation_dir(simulation_id), "simulation_config.json")
        
        if not os.path.exists(config_path):
            return jsonify({
                "success": False,
                "error": "Config file does not exist, please call /prepare endpoint first"
            }), 404
        
        return send_file(
            config_path,
            as_attachment=True,
            download_name="simulation_config.json"
        )
        
    except Exception as e:
        return error_response(e, "Failed to download config")


@simulation_bp.route('/script/<script_name>/download', methods=['GET'])
def download_simulation_script(script_name: str):
    """
    Download simulation run script file (common scripts, located in backend/scripts/)

    Allowed script_name values:
        - run_twitter_simulation.py
        - run_reddit_simulation.py
        - run_parallel_simulation.py
        - action_logger.py
    """
    try:
        # Scripts are in backend/scripts/ directory
        scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../scripts'))
        
        # Validate script name
        allowed_scripts = [
            "run_twitter_simulation.py",
            "run_reddit_simulation.py", 
            "run_parallel_simulation.py",
            "action_logger.py"
        ]
        
        if script_name not in allowed_scripts:
            return jsonify({
                "success": False,
                "error": f"Unknown script, allowed: {allowed_scripts}"
            }), 400
        
        script_path = os.path.join(scripts_dir, script_name)
        
        if not os.path.exists(script_path):
            return jsonify({
                "success": False,
                "error": f"Script file does not exist: {script_name}"
            }), 404
        
        return send_file(
            script_path,
            as_attachment=True,
            download_name=script_name
        )
        
    except Exception as e:
        return error_response(e, "Failed to download script")


# ============== Profile Generation Endpoints (Standalone) ==============

def _project_of_graph(graph_id):
    """The caller's project that owns ``graph_id`` (None when not user-scoped)."""
    if not user_scoped():
        return None
    company = current_company()
    for project in ProjectManager.list_projects(limit=1_000_000):
        if project.graph_id == graph_id and project.company_id == company:
            return project.project_id
    return None


@simulation_bp.route('/generate-profiles', methods=['POST'])
def generate_profiles():
    """
    Generate OASIS Agent Profiles directly from graph (without creating a simulation)

    Runs as a background task (one LLM call per entity can take minutes).
    Poll GET /api/graph/task/<task_id>; the profiles are in the task result.

    Request (JSON):
        {
            "graph_id": "mirofish_xxxx",     // Required
            "entity_types": ["Student"],      // Optional
            "use_llm": true,                  // Optional
            "platform": "reddit"              // Optional: reddit (default) / twitter
        }

    Response (202):
        {"success": true, "data": {"task_id": "...", "graph_id": "...", "platform": "reddit"}}
    """
    try:
        data = request.get_json() or {}
        
        graph_id = data.get('graph_id')
        if not graph_id:
            return jsonify({
                "success": False,
                "error": "Please provide graph_id"
            }), 400
        
        entity_types = parse_string_list(data.get('entity_types'), 'entity_types')
        use_llm = parse_bool(data.get('use_llm'), 'use_llm', default=True)
        platform = parse_platform(data.get('platform'), QUERY_PLATFORMS, default='reddit')
        
        charge = caps.charge_stage(_project_of_graph(graph_id), 'prepare')
        task_manager = TaskManager()
        try:
            task_id = task_manager.create_task(
                task_type="profiles_generate",
                metadata={"graph_id": graph_id, "platform": platform}
            )
            caps.remember_charge(task_id, charge)
        except BaseException:
            caps.refund(charge)
            raise
        
        def run_generate_profiles():
            try:
                task_manager.update_task(
                    task_id, status=TaskStatus.PROCESSING, progress=5,
                    message="Reading graph entities..."
                )
                reader = ZepEntityReader()
                filtered = reader.filter_defined_entities(
                    graph_id=graph_id,
                    defined_entity_types=entity_types,
                    enrich_with_edges=True
                )
                if filtered.filtered_count == 0:
                    caps.refund(charge)
                    task_manager.fail_task(task_id, "No matching entities found")
                    return
        
                task_manager.update_task(
                    task_id, progress=20,
                    message=f"Generating {filtered.filtered_count} profiles..."
                )
                generator = OasisProfileGenerator()
                profiles = generator.generate_profiles_from_entities(
                    entities=filtered.entities,
                    use_llm=use_llm
                )
        
                if platform == "twitter":
                    profiles_data = [p.to_twitter_format() for p in profiles]
                else:
                    profiles_data = [p.to_reddit_format() for p in profiles]

                task_manager.complete_task(task_id, {
                    "platform": platform,
                    "entity_types": list(filtered.entity_types),
                    "count": len(profiles_data),
                    "profiles": profiles_data
                })
            except Exception as e:
                # Give the run back first: recording the failure may fail too.
                caps.refund(charge)
                task_manager.fail_task(task_id, public_task_error(e, "Failed to generate profiles"))

        try:
            submit_job(run_generate_profiles)
        except BaseException:
            caps.refund(charge)
            task_manager.fail_task(task_id, "Failed to start profile generation")
            raise
        
        return jsonify({
            "success": True,
            "data": {
                "task_id": task_id,
                "graph_id": graph_id,
                "platform": platform,
                "message": "Profile generation started, query progress via /api/graph/task/{task_id}"
            }
        }), 202
        
    except Exception as e:
        return error_response(e, "Failed to generate profiles")


# ============== Simulation Run Control Endpoints ==============

@simulation_bp.route('/start', methods=['POST'])
def start_simulation():
    """
    Start running simulation

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",          // Required, simulation ID
            "platform": "parallel",                // Optional: twitter / reddit / parallel (default)
            "max_rounds": 100,                     // Optional: max simulation rounds, to truncate overly long simulations
            "enable_graph_memory_update": false,   // Optional: whether to dynamically update Agent activities to Zep graph memory
            "agent_memory": "medium",              // Optional: light / medium / heavy, how much history each agent keeps
            "force": false                         // Optional: force restart (stops running simulation and clears logs)
        }

    About agent_memory:
        - light: each agent keeps its last ~12k tokens of history (cheapest)
        - medium: ~24k tokens
        - heavy: everything (no cap); cost grows with run length
        - Omitted: SWARM_CONTEXT_TOKEN_LIMIT from the environment, else medium

    About the force parameter:
        - When enabled, if simulation is running or completed, it will first stop and clear run logs
        - Cleared content includes: run_state.json, actions.jsonl, simulation.log, etc.
        - Does NOT clear config files (simulation_config.json) or profile files
        - Suitable for scenarios requiring re-running the simulation

    About enable_graph_memory_update:
        - When enabled, all Agent activities (posts, comments, likes, etc.) are updated to Zep graph in real-time
        - This allows the graph to "remember" the simulation process for subsequent analysis or AI conversations
        - Requires the associated project to have a valid graph_id
        - Uses batch update mechanism to reduce API call count

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "runner_status": "running",
                "process_pid": 12345,
                "twitter_running": true,
                "reddit_running": true,
                "started_at": "2025-12-01T10:00:00",
                "graph_memory_update_enabled": true,  // Whether graph memory update is enabled
                "force_restarted": true               // Whether this was a forced restart
            }
        }
    """
    try:
        data = request.get_json() or {}

        simulation_id = data.get('simulation_id')
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400

        platform = parse_platform(data.get('platform'), BODY_PLATFORMS, default='parallel')
        # Optional: max simulation rounds (capped so one request can't run for days)
        max_rounds = parse_int(
            data.get('max_rounds'), 'max_rounds',
            minimum=1, maximum=Config.MAX_SIMULATION_ROUNDS
        )
        max_rounds = caps.clamp_rounds(max_rounds)
        # Optional: enable graph memory update
        enable_graph_memory_update = parse_bool(
            data.get('enable_graph_memory_update'), 'enable_graph_memory_update'
        )
        force = parse_bool(data.get('force'), 'force')  # Optional: force restart
        agent_memory = parse_platform(
            data.get('agent_memory'), SimulationRunner.AGENT_MEMORY_LEVELS, name='agent_memory'
        )

        # Check if simulation is ready
        manager = SimulationManager()
        state = manager.get_simulation(simulation_id)

        if not state:
            return jsonify({
                "success": False,
                "error": f"Simulation does not exist: {simulation_id}"
            }), 404

        # Limits for signed-in users, decided before anything is stopped, wiped
        # or rewritten: a refusal must leave the simulation as it was. The
        # simulation being restarted doesn't count as another running one.
        # A run that failed on our side can be retried once in the same run:
        # the pre-check allows for that, and the charge below applies it.
        forgive = caps.failed_attempt(simulation_id)
        # The runs limit first: a company that used its run sees that notice.
        caps.check_stage(state.project_id, 'simulate', forgive=forgive)
        caps.ensure_none_running(exclude=simulation_id)

        force_restarted = False
        
        # Smart status handling: allow restart if preparation is complete
        if state.status != SimulationStatus.READY:
            # Check if preparation is complete
            is_prepared, prepare_info = _check_simulation_prepared(simulation_id)

            if is_prepared:
                # Preparation complete, check if there's a running process
                if state.status == SimulationStatus.RUNNING:
                    # Check if simulation process is actually running
                    run_state = SimulationRunner.get_run_state(simulation_id)
                    if run_state and run_state.runner_status.value == "running":
                        # Process is indeed running
                        if force:
                            # Force mode: stop running simulation
                            logger.info(f"Force mode: stopping running simulation {simulation_id}")
                            try:
                                SimulationRunner.stop_simulation(simulation_id)
                            except Exception as e:
                                logger.warning(f"Warning while stopping simulation: {str(e)}")
                        else:
                            return jsonify({
                                "success": False,
                                "error": "Simulation is currently running, please call /stop endpoint first, or use force=true to force restart"
                            }), 400

                # If force mode, clean up run logs
                if force:
                    logger.info(f"Force mode: cleaning simulation logs {simulation_id}")
                    cleanup_result = SimulationRunner.cleanup_simulation_logs(simulation_id)
                    if not cleanup_result.get("success"):
                        logger.warning(f"Warning while cleaning logs: {cleanup_result.get('errors')}")
                    force_restarted = True

                # Process doesn't exist or has ended, reset status to ready
                logger.info(f"Simulation {simulation_id} preparation complete, resetting status to ready (original status: {state.status.value})")
                state.status = SimulationStatus.READY
                manager.save_simulation_state(state)
            else:
                # Preparation incomplete
                return jsonify({
                    "success": False,
                    "error": f"Simulation not ready, current status: {state.status.value}, please call /prepare endpoint first"
                }), 400
        
        # Get graph ID (for graph memory update)
        graph_id = None
        if enable_graph_memory_update:
            # Get graph_id from simulation state or project
            graph_id = state.graph_id
            if not graph_id:
                # Try to get from project
                project = ProjectManager.get_project(state.project_id)
                if project:
                    graph_id = project.graph_id
            
            if not graph_id:
                return jsonify({
                    "success": False,
                    "error": "Enabling graph memory update requires a valid graph_id, please ensure the project has built a graph"
                }), 400
            
            logger.info(f"Graph memory update enabled: simulation_id={simulation_id}, graph_id={graph_id}")
        
        # The run is counted (or a failed one forgiven) after every check that
        # can refuse the start, just before the runner is called. A refusal by
        # the runner gives back exactly what the charge changed.
        attempt = uuid.uuid4().hex
        charge = caps.charge_stage(state.project_id, 'simulate',
                                   owner=(simulation_id, attempt), forgive=forgive)
        try:
            run_state = SimulationRunner.start_simulation(
                simulation_id=simulation_id,
                platform=platform,
                max_rounds=max_rounds,
                enable_graph_memory_update=enable_graph_memory_update,
                graph_id=graph_id,
                agent_memory=agent_memory,
                attempt=attempt,
            )
        except BaseException:
            caps.refund(charge)
            raise
        
        # Update simulation status
        state.status = SimulationStatus.RUNNING
        manager.save_simulation_state(state)
        
        response_data = run_state.to_dict()
        if max_rounds:
            response_data['max_rounds_applied'] = max_rounds
        response_data['graph_memory_update_enabled'] = enable_graph_memory_update
        if agent_memory:
            response_data['agent_memory'] = agent_memory
        response_data['force_restarted'] = force_restarted
        if enable_graph_memory_update:
            response_data['graph_id'] = graph_id
        
        return jsonify({
            "success": True,
            "data": response_data
        })
        
    except ValueError as e:
        message = str(e)
        # Capacity / conflict errors from SimulationRunner get distinct codes so
        # clients can tell "try later" apart from "bad request".
        if message.startswith("Too many simulations running"):
            status = 429
        elif message.startswith("Simulation already running"):
            status = 409
        else:
            status = 400
        return jsonify({
            "success": False,
            "error": message
        }), status
        
    except Exception as e:
        return error_response(e, "Failed to start simulation")


@simulation_bp.route('/stop', methods=['POST'])
def stop_simulation():
    """
    Stop simulation

    Request (JSON):
        {
            "simulation_id": "sim_xxxx"  // Required, simulation ID
        }

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "runner_status": "stopped",
                "completed_at": "2025-12-01T12:00:00"
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400
        
        run_state = SimulationRunner.stop_simulation(simulation_id)
        
        # Update simulation status
        manager = SimulationManager()
        state = manager.get_simulation(simulation_id)
        if state:
            state.status = SimulationStatus.PAUSED
            manager.save_simulation_state(state)
        
        return jsonify({
            "success": True,
            "data": run_state.to_dict()
        })
        
    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 400
        
    except Exception as e:
        return error_response(e, "Failed to stop simulation")


# ============== Real-time Status Monitoring Endpoints ==============

@simulation_bp.route('/<simulation_id>/run-status', methods=['GET'])
def get_run_status(simulation_id: str):
    """
    Get simulation run real-time status (for frontend polling)

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "runner_status": "running",
                "current_round": 5,
                "total_rounds": 144,
                "progress_percent": 3.5,
                "simulated_hours": 2,
                "total_simulation_hours": 72,
                "twitter_running": true,
                "reddit_running": true,
                "twitter_actions_count": 150,
                "reddit_actions_count": 200,
                "total_actions_count": 350,
                "started_at": "2025-12-01T10:00:00",
                "updated_at": "2025-12-01T10:30:00"
            }
        }
    """
    try:
        run_state = SimulationRunner.get_run_state(simulation_id)
        
        if not run_state:
            return jsonify({
                "success": True,
                "data": {
                    "simulation_id": simulation_id,
                    "runner_status": "idle",
                    "current_round": 0,
                    "total_rounds": 0,
                    "progress_percent": 0,
                    "twitter_actions_count": 0,
                    "reddit_actions_count": 0,
                    "total_actions_count": 0,
                }
            })
        
        return jsonify({
            "success": True,
            "data": run_state.to_dict()
        })
        
    except Exception as e:
        return error_response(e, "Failed to get run status")


@simulation_bp.route('/<simulation_id>/run-status/detail', methods=['GET'])
def get_run_status_detail(simulation_id: str):
    """
    Get detailed simulation run status (includes all actions)

    Used for frontend real-time display

    Query parameters:
        platform: Filter by platform (twitter/reddit, optional)

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "runner_status": "running",
                "current_round": 5,
                ...
                "all_actions": [
                    {
                        "round_num": 5,
                        "timestamp": "2025-12-01T10:30:00",
                        "platform": "twitter",
                        "agent_id": 3,
                        "agent_name": "Agent Name",
                        "action_type": "CREATE_POST",
                        "action_args": {"content": "..."},
                        "result": null,
                        "success": true
                    },
                    ...
                ],
                "twitter_actions": [...],  # All Twitter platform actions
                "reddit_actions": [...]    # All Reddit platform actions
            }
        }
    """
    try:
        run_state = SimulationRunner.get_run_state(simulation_id)
        platform_filter = parse_platform(request.args.get('platform'), QUERY_PLATFORMS)
        
        if not run_state:
            return jsonify({
                "success": True,
                "data": {
                    "simulation_id": simulation_id,
                    "runner_status": "idle",
                    "all_actions": [],
                    "twitter_actions": [],
                    "reddit_actions": []
                }
            })
        
        # Get complete action list
        all_actions = SimulationRunner.get_all_actions(
            simulation_id=simulation_id,
            platform=platform_filter
        )
        
        # Get actions by platform
        twitter_actions = SimulationRunner.get_all_actions(
            simulation_id=simulation_id,
            platform="twitter"
        ) if not platform_filter or platform_filter == "twitter" else []
        
        reddit_actions = SimulationRunner.get_all_actions(
            simulation_id=simulation_id,
            platform="reddit"
        ) if not platform_filter or platform_filter == "reddit" else []
        
        # Get current round actions (recent_actions only shows the latest round)
        current_round = run_state.current_round
        recent_actions = SimulationRunner.get_all_actions(
            simulation_id=simulation_id,
            platform=platform_filter,
            round_num=current_round
        ) if current_round > 0 else []
        
        # Get basic status info
        result = run_state.to_dict()
        result["all_actions"] = [a.to_dict() for a in all_actions]
        result["twitter_actions"] = [a.to_dict() for a in twitter_actions]
        result["reddit_actions"] = [a.to_dict() for a in reddit_actions]
        result["rounds_count"] = len(run_state.rounds)
        # recent_actions only shows the latest round's content from both platforms
        result["recent_actions"] = [a.to_dict() for a in recent_actions]
        
        return jsonify({
            "success": True,
            "data": result
        })
        
    except Exception as e:
        return error_response(e, "Failed to get detailed status")


@simulation_bp.route('/<simulation_id>/actions', methods=['GET'])
def get_simulation_actions(simulation_id: str):
    """
    Get Agent action history from simulation

    Query parameters:
        limit: Return count (default 100)
        offset: Offset (default 0)
        platform: Filter by platform (twitter/reddit)
        agent_id: Filter by Agent ID
        round_num: Filter by round number

    Response:
        {
            "success": true,
            "data": {
                "count": 100,
                "actions": [...]
            }
        }
    """
    try:
        limit = query_int('limit', default=100, minimum=1, maximum=1000)
        offset = query_int('offset', default=0, minimum=0)
        platform = parse_platform(request.args.get('platform'), QUERY_PLATFORMS)
        agent_id = query_int('agent_id', default=None, minimum=0)
        round_num = query_int('round_num', default=None, minimum=0)
        
        actions = SimulationRunner.get_actions(
            simulation_id=simulation_id,
            limit=limit,
            offset=offset,
            platform=platform,
            agent_id=agent_id,
            round_num=round_num
        )
        
        return jsonify({
            "success": True,
            "data": {
                "count": len(actions),
                "actions": [a.to_dict() for a in actions]
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get action history")


@simulation_bp.route('/<simulation_id>/timeline', methods=['GET'])
def get_simulation_timeline(simulation_id: str):
    """
    Get simulation timeline (summarized by round)

    Used for frontend progress bar and timeline view

    Query parameters:
        start_round: Starting round (default 0)
        end_round: Ending round (default all)

    Returns summary information per round
    """
    try:
        start_round = query_int('start_round', default=0, minimum=0)
        end_round = query_int('end_round', default=None, minimum=0)
        
        timeline = SimulationRunner.get_timeline(
            simulation_id=simulation_id,
            start_round=start_round,
            end_round=end_round
        )
        
        return jsonify({
            "success": True,
            "data": {
                "rounds_count": len(timeline),
                "timeline": timeline
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get timeline")


@simulation_bp.route('/<simulation_id>/agent-stats', methods=['GET'])
def get_agent_stats(simulation_id: str):
    """
    Get statistics for each Agent

    Used for frontend display of Agent activity rankings, action distribution, etc.
    """
    try:
        stats = SimulationRunner.get_agent_stats(simulation_id)
        
        return jsonify({
            "success": True,
            "data": {
                "agents_count": len(stats),
                "stats": stats
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get Agent stats")


# ============== Database Query Endpoints ==============

@simulation_bp.route('/<simulation_id>/posts', methods=['GET'])
def get_simulation_posts(simulation_id: str):
    """
    Get posts from simulation

    Query parameters:
        platform: Platform type (twitter/reddit)
        limit: Return count (default 50)
        offset: Offset

    Returns post list (read from SQLite database)
    """
    try:
        # platform is part of the DB file name, so it must be allowlisted;
        # a negative LIMIT would make SQLite return the whole table.
        platform = parse_platform(request.args.get('platform'), QUERY_PLATFORMS, default='reddit')
        limit = query_int('limit', default=50, minimum=1, maximum=500)
        offset = query_int('offset', default=0, minimum=0)
        
        sim_dir = _simulation_dir(simulation_id)
        
        db_file = f"{platform}_simulation.db"
        db_path = os.path.join(sim_dir, db_file)
        
        if not os.path.exists(db_path):
            return jsonify({
                "success": True,
                "data": {
                    "platform": platform,
                    "count": 0,
                    "posts": [],
                    "message": "Database does not exist, simulation may not have been run yet"
                }
            })
        
        import sqlite3
        conn = _connect_readonly(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        try:
            cursor.execute("""
                SELECT * FROM post 
                ORDER BY created_at DESC 
                LIMIT ? OFFSET ?
            """, (limit, offset))
            
            posts = [dict(row) for row in cursor.fetchall()]
            
            cursor.execute("SELECT COUNT(*) FROM post")
            total = cursor.fetchone()[0]

        except sqlite3.OperationalError:
            posts = []
            total = 0
        finally:
            conn.close()
        
        return jsonify({
            "success": True,
            "data": {
                "platform": platform,
                "total": total,
                "count": len(posts),
                "posts": posts
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get posts")


@simulation_bp.route('/<simulation_id>/comments', methods=['GET'])
def get_simulation_comments(simulation_id: str):
    """
    Get comments from simulation (Reddit only)

    Query parameters:
        post_id: Filter by post ID (optional)
        limit: Return count
        offset: Offset
    """
    try:
        post_id = query_int('post_id', default=None, minimum=0)
        limit = query_int('limit', default=50, minimum=1, maximum=500)
        offset = query_int('offset', default=0, minimum=0)
        
        sim_dir = _simulation_dir(simulation_id)
        
        db_path = os.path.join(sim_dir, "reddit_simulation.db")
        
        if not os.path.exists(db_path):
            return jsonify({
                "success": True,
                "data": {
                    "count": 0,
                    "comments": []
                }
            })
        
        import sqlite3
        conn = _connect_readonly(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        try:
            if post_id is not None:
                cursor.execute("""
                    SELECT * FROM comment 
                    WHERE post_id = ?
                    ORDER BY created_at DESC 
                    LIMIT ? OFFSET ?
                """, (post_id, limit, offset))
            else:
                cursor.execute("""
                    SELECT * FROM comment 
                    ORDER BY created_at DESC 
                    LIMIT ? OFFSET ?
                """, (limit, offset))
            
            comments = [dict(row) for row in cursor.fetchall()]

        except sqlite3.OperationalError:
            comments = []
        finally:
            conn.close()
        
        return jsonify({
            "success": True,
            "data": {
                "count": len(comments),
                "comments": comments
            }
        })
        
    except Exception as e:
        return error_response(e, "Failed to get comments")


# ============== Interview Endpoints ==============

@simulation_bp.route('/interview', methods=['POST'])
def interview_agent():
    """
    Interview a single Agent

    Note: This feature requires the simulation environment to be running (entered command-waiting mode after completing simulation loop)

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",       // Required, simulation ID
            "agent_id": 0,                     // Required, Agent ID
            "prompt": "What do you think about this?",  // Required, interview question
            "platform": "twitter",             // Optional, specify platform (twitter/reddit)
                                               // Not specified: dual-platform simulation interviews both platforms simultaneously
            "timeout": 60                      // Optional, timeout in seconds, default 60
        }

    Response (platform not specified, dual-platform mode):
        {
            "success": true,
            "data": {
                "agent_id": 0,
                "prompt": "What do you think about this?",
                "result": {
                    "agent_id": 0,
                    "prompt": "...",
                    "platforms": {
                        "twitter": {"agent_id": 0, "response": "...", "platform": "twitter"},
                        "reddit": {"agent_id": 0, "response": "...", "platform": "reddit"}
                    }
                },
                "timestamp": "2025-12-08T10:00:01"
            }
        }

    Response (platform specified):
        {
            "success": true,
            "data": {
                "agent_id": 0,
                "prompt": "What do you think about this?",
                "result": {
                    "agent_id": 0,
                    "response": "I think...",
                    "platform": "twitter",
                    "timestamp": "2025-12-08T10:00:00"
                },
                "timestamp": "2025-12-08T10:00:01"
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        timeout = _clamp_timeout(data.get('timeout', 60), 60)
        
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400
        
        if data.get('agent_id') is None:
            return jsonify({
                "success": False,
                "error": "Please provide agent_id"
            }), 400
        agent_id = _parse_agent_id(data.get('agent_id'))
        prompt = require_text(data.get('prompt'), 'prompt (interview question)', max_chars=MAX_PROMPT_CHARS)
        # Optional: twitter/reddit/None
        platform = parse_platform(data.get('platform'), QUERY_PLATFORMS)
        
        # Check environment status
        if not SimulationRunner.check_env_alive(simulation_id):
            return jsonify({
                "success": False,
                "error": "Simulation environment is not running or has been closed. Please ensure the simulation has completed and entered command-waiting mode."
            }), 400
        
        # Optimize prompt, add prefix to prevent Agent from invoking tools
        optimized_prompt = optimize_interview_prompt(prompt)
        
        with caps.interview_questions(1) as q:
            result = SimulationRunner.interview_agent(
                simulation_id=simulation_id,
                agent_id=agent_id,
                prompt=optimized_prompt,
                platform=platform,
                timeout=timeout
            )
            q.refund_if_not_run(result)

        return jsonify({
            "success": result.get("success", False),
            "data": result
        })
        
    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 400
        
    except TimeoutError as e:
        return jsonify({
            "success": False,
            "error": f"Timed out waiting for Interview response: {str(e)}"
        }), 504
        
    except Exception as e:
        return error_response(e, "Interview failed")


@simulation_bp.route('/interview/batch', methods=['POST'])
def interview_agents_batch():
    """
    Batch interview multiple Agents

    Note: This feature requires the simulation environment to be running

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",       // Required, simulation ID
            "interviews": [                    // Required, interview list
                {
                    "agent_id": 0,
                    "prompt": "What do you think about A?",
                    "platform": "twitter"      // Optional, specify platform for this Agent
                },
                {
                    "agent_id": 1,
                    "prompt": "What do you think about B?"  // If platform not specified, uses default
                }
            ],
            "platform": "reddit",              // Optional, default platform (overridden by each item's platform)
                                               // Not specified: dual-platform simulation interviews each Agent on both platforms
            "timeout": 120                     // Optional, timeout in seconds, default 120
        }

    Response:
        {
            "success": true,
            "data": {
                "interviews_count": 2,
                "result": {
                    "interviews_count": 4,
                    "results": {
                        "twitter_0": {"agent_id": 0, "response": "...", "platform": "twitter"},
                        "reddit_0": {"agent_id": 0, "response": "...", "platform": "reddit"},
                        "twitter_1": {"agent_id": 1, "response": "...", "platform": "twitter"},
                        "reddit_1": {"agent_id": 1, "response": "...", "platform": "reddit"}
                    }
                },
                "timestamp": "2025-12-08T10:00:01"
            }
        }
    """
    try:
        data = request.get_json() or {}

        simulation_id = data.get('simulation_id')
        interviews = data.get('interviews')
        platform = parse_platform(data.get('platform'), QUERY_PLATFORMS)  # Optional: twitter/reddit/None
        timeout = _clamp_timeout(data.get('timeout', 120), 120)

        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400

        if not interviews or not isinstance(interviews, list):
            return jsonify({
                "success": False,
                "error": "Please provide interviews (interview list)"
            }), 400

        if len(interviews) > MAX_BATCH_INTERVIEWS:
            raise InputError(f"At most {MAX_BATCH_INTERVIEWS} interviews per batch")

        # Validate each interview item
        for i, interview in enumerate(interviews):
            if not isinstance(interview, dict):
                raise InputError(f"Interview list item {i+1} must be an object")
            if 'agent_id' not in interview:
                return jsonify({
                    "success": False,
                    "error": f"Interview list item {i+1} is missing agent_id"
                }), 400
            if 'prompt' not in interview:
                return jsonify({
                    "success": False,
                    "error": f"Interview list item {i+1} is missing prompt"
                }), 400
            _parse_agent_id(interview.get('agent_id'), f"Interview list item {i+1} agent_id")
            require_text(interview.get('prompt'), f"Interview list item {i+1} prompt", max_chars=MAX_PROMPT_CHARS)
            # Validate each item's platform (if present)
            parse_platform(interview.get('platform'), QUERY_PLATFORMS, name=f"Interview list item {i+1} platform")

        # Check environment status
        if not SimulationRunner.check_env_alive(simulation_id):
            return jsonify({
                "success": False,
                "error": "Simulation environment is not running or has been closed. Please ensure the simulation has completed and entered command-waiting mode."
            }), 400

        # Optimize each interview item's prompt, add prefix to prevent Agent from invoking tools
        optimized_interviews = []
        for interview in interviews:
            optimized_interview = interview.copy()
            optimized_interview['prompt'] = optimize_interview_prompt(interview.get('prompt', ''))
            optimized_interviews.append(optimized_interview)

        with caps.interview_questions(len(interviews)) as q:
            result = SimulationRunner.interview_agents_batch(
                simulation_id=simulation_id,
                interviews=optimized_interviews,
                platform=platform,
                timeout=timeout
            )
            q.refund_if_not_run(result)

        return jsonify({
            "success": result.get("success", False),
            "data": result
        })

    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 400

    except TimeoutError as e:
        return jsonify({
            "success": False,
            "error": f"Timed out waiting for batch Interview response: {str(e)}"
        }), 504

    except Exception as e:
        return error_response(e, "Batch Interview failed")


@simulation_bp.route('/interview/all', methods=['POST'])
def interview_all_agents():
    """
    Global interview - interview all Agents with the same question

    Note: This feature requires the simulation environment to be running

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",            // Required, simulation ID
            "prompt": "What is your overall view on this?",  // Required, interview question (same question for all Agents)
            "platform": "reddit",                   // Optional, specify platform (twitter/reddit)
                                                    // Not specified: dual-platform simulation interviews each Agent on both platforms
            "timeout": 180                          // Optional, timeout in seconds, default 180
        }

    Returns:
        {
            "success": true,
            "data": {
                "interviews_count": 50,
                "result": {
                    "interviews_count": 100,
                    "results": {
                        "twitter_0": {"agent_id": 0, "response": "...", "platform": "twitter"},
                        "reddit_0": {"agent_id": 0, "response": "...", "platform": "reddit"},
                        ...
                    }
                },
                "timestamp": "2025-12-08T10:00:01"
            }
        }
    """
    try:
        data = request.get_json() or {}

        simulation_id = data.get('simulation_id')
        platform = parse_platform(data.get('platform'), QUERY_PLATFORMS)  # Optional: twitter/reddit/None
        timeout = _clamp_timeout(data.get('timeout', 180), 180)

        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400

        prompt = require_text(data.get('prompt'), 'prompt (interview question)', max_chars=MAX_PROMPT_CHARS)

        # Check environment status
        if not SimulationRunner.check_env_alive(simulation_id):
            return jsonify({
                "success": False,
                "error": "Simulation environment is not running or has been closed. Please ensure the simulation has completed and entered command-waiting mode."
            }), 400

        # Optimize prompt, add prefix to prevent Agent from invoking tools
        optimized_prompt = optimize_interview_prompt(prompt)

        # One question per agent (an agent on two platforms counts once). With
        # no config there is nothing to count; the call below reports the error.
        agent_count = 0
        if user_scoped():
            config = SimulationManager().get_simulation_config(simulation_id) or {}
            agent_count = len(config.get('agent_configs', []))
        with caps.interview_questions(agent_count) as q:
            result = SimulationRunner.interview_all_agents(
                simulation_id=simulation_id,
                prompt=optimized_prompt,
                platform=platform,
                timeout=timeout
            )
            q.refund_if_not_run(result)

        return jsonify({
            "success": result.get("success", False),
            "data": result
        })

    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 400

    except TimeoutError as e:
        return jsonify({
            "success": False,
            "error": f"Timed out waiting for global Interview response: {str(e)}"
        }), 504

    except Exception as e:
        return error_response(e, "Global Interview failed")


@simulation_bp.route('/interview/history', methods=['POST'])
def get_interview_history():
    """
    Get Interview history

    Reads all Interview records from simulation database

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",  // Required, simulation ID
            "platform": "reddit",          // Optional, platform type (reddit/twitter)
                                           // Not specified: returns history from both platforms
            "agent_id": 0,                 // Optional, only get interview history for this Agent
            "limit": 100                   // Optional, return count, default 100
        }

    Response:
        {
            "success": true,
            "data": {
                "count": 10,
                "history": [
                    {
                        "agent_id": 0,
                        "response": "I think...",
                        "prompt": "What do you think about this?",
                        "timestamp": "2025-12-08T10:00:00",
                        "platform": "reddit"
                    },
                    ...
                ]
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        # Not specified: returns history from both platforms
        platform = parse_platform(data.get('platform'), QUERY_PLATFORMS)
        agent_id = parse_int(data.get('agent_id'), 'agent_id', minimum=0)
        limit = parse_int(data.get('limit'), 'limit', default=100, minimum=1, maximum=1000)
        
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400

        history = SimulationRunner.get_interview_history(
            simulation_id=simulation_id,
            platform=platform,
            agent_id=agent_id,
            limit=limit
        )

        return jsonify({
            "success": True,
            "data": {
                "count": len(history),
                "history": history
            }
        })

    except Exception as e:
        return error_response(e, "Failed to get Interview history")


@simulation_bp.route('/env-status', methods=['POST'])
def get_env_status():
    """
    Get simulation environment status

    Check if simulation environment is alive (can receive Interview commands)

    Request (JSON):
        {
            "simulation_id": "sim_xxxx"  // Required, simulation ID
        }

    Response:
        {
            "success": true,
            "data": {
                "simulation_id": "sim_xxxx",
                "env_alive": true,
                "twitter_available": true,
                "reddit_available": true,
                "message": "Environment is running and can receive Interview commands"
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400

        env_alive = SimulationRunner.check_env_alive(simulation_id)
        
        # Get more detailed status info
        env_status = SimulationRunner.get_env_status_detail(simulation_id)

        if env_alive:
            message = "Environment is running and can receive Interview commands"
        else:
            message = "Environment is not running or has been closed"

        return jsonify({
            "success": True,
            "data": {
                "simulation_id": simulation_id,
                "env_alive": env_alive,
                "twitter_available": env_status.get("twitter_available", False),
                "reddit_available": env_status.get("reddit_available", False),
                "message": message
            }
        })

    except Exception as e:
        return error_response(e, "Failed to get environment status")


@simulation_bp.route('/close-env', methods=['POST'])
def close_simulation_env():
    """
    Close simulation environment

    Sends a close environment command to the simulation, allowing it to gracefully exit command-waiting mode.

    Note: This differs from /stop endpoint. /stop forcefully terminates the process,
    while this endpoint lets the simulation gracefully close the environment and exit.

    Request (JSON):
        {
            "simulation_id": "sim_xxxx",  // Required, simulation ID
            "timeout": 30                  // Optional, timeout in seconds, default 30
        }

    Response:
        {
            "success": true,
            "data": {
                "message": "Close environment command sent",
                "result": {...},
                "timestamp": "2025-12-08T10:00:01"
            }
        }
    """
    try:
        data = request.get_json() or {}
        
        simulation_id = data.get('simulation_id')
        timeout = _clamp_timeout(data.get('timeout', 30), 30)
        
        if not simulation_id:
            return jsonify({
                "success": False,
                "error": "Please provide simulation_id"
            }), 400
        
        result = SimulationRunner.close_simulation_env(
            simulation_id=simulation_id,
            timeout=timeout
        )
        
        # Update simulation status
        manager = SimulationManager()
        state = manager.get_simulation(simulation_id)
        if state:
            state.status = SimulationStatus.COMPLETED
            manager.save_simulation_state(state)
        
        return jsonify({
            "success": result.get("success", False),
            "data": result
        })
        
    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 400
        
    except Exception as e:
        return error_response(e, "Failed to close environment")
