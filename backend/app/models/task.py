"""
Task Status Management
Used for tracking long-running tasks (such as graph building)

Tasks are kept in memory and mirrored to ``uploads/tasks/<task_id>.json`` so
their status survives a backend restart. Background jobs run in-process, so a
task that was still pending/processing when the process stopped can never
finish; on startup such tasks are marked failed ("interrupted by restart")
instead of polling forever.
"""

import os
import json
import time
import uuid
import threading
from datetime import datetime, timedelta
from enum import Enum
from typing import Dict, Any, Optional
from dataclasses import dataclass, field

from ..config import Config
from ..utils.atomic_io import atomic_write_json
from ..utils.identity import current_company
from ..utils.logger import get_logger

logger = get_logger('mirofish.tasks')

# Progress-only updates are persisted at most this often per task; status,
# result and error changes are always persisted immediately.
_PERSIST_INTERVAL_SECONDS = 1.0

INTERRUPTED_MESSAGE = "Interrupted by a server restart. Please start it again."


class TaskStatus(str, Enum):
    """Task Status Enum"""
    PENDING = "pending"          # Waiting
    PROCESSING = "processing"    # In progress
    COMPLETED = "completed"      # Completed
    FAILED = "failed"            # Failed


ACTIVE_STATUSES = (TaskStatus.PENDING, TaskStatus.PROCESSING)


@dataclass
class Task:
    """Task Data Class"""
    task_id: str
    task_type: str
    status: TaskStatus
    created_at: datetime
    updated_at: datetime
    progress: int = 0              # Overall progress percentage 0-100
    message: str = ""              # Status message
    result: Optional[Dict] = None  # Task result
    error: Optional[str] = None    # Error information
    metadata: Dict = field(default_factory=dict)  # Additional metadata
    progress_detail: Dict = field(default_factory=dict)  # Detailed progress information

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary"""
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "progress": self.progress,
            "message": self.message,
            "progress_detail": self.progress_detail,
            "result": self.result,
            "error": self.error,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Task':
        return cls(
            task_id=data["task_id"],
            task_type=data.get("task_type", ""),
            status=TaskStatus(data.get("status", TaskStatus.FAILED.value)),
            created_at=datetime.fromisoformat(data["created_at"]),
            updated_at=datetime.fromisoformat(data.get("updated_at") or data["created_at"]),
            progress=data.get("progress", 0),
            message=data.get("message", ""),
            result=data.get("result"),
            error=data.get("error"),
            metadata=data.get("metadata") or {},
            progress_detail=data.get("progress_detail") or {},
        )


class TaskManager:
    """
    Task Manager
    Thread-safe task status management, persisted to disk
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        """Singleton pattern"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    instance = super().__new__(cls)
                    instance._tasks: Dict[str, Task] = {}
                    instance._task_lock = threading.Lock()
                    instance._last_persist: Dict[str, float] = {}
                    instance._tasks_dir = Config.TASKS_DIR
                    instance._load_from_disk()
                    cls._instance = instance
        return cls._instance

    # ---------- persistence ----------

    def _task_path(self, task_id: str) -> str:
        return os.path.join(self._tasks_dir, f"{task_id}.json")

    def _persist(self, task: Task) -> None:
        """Write ``task`` to disk. Caller holds ``_task_lock``."""
        try:
            atomic_write_json(self._task_path(task.task_id), task.to_dict())
            self._last_persist[task.task_id] = time.monotonic()
        except Exception as e:
            # Persistence is best-effort: losing it only affects restarts.
            logger.warning(f"Failed to persist task {task.task_id}: {e}")

    def _load_from_disk(self) -> None:
        if not os.path.isdir(self._tasks_dir):
            return
        interrupted = 0
        for name in os.listdir(self._tasks_dir):
            if not name.endswith('.json'):
                continue
            path = os.path.join(self._tasks_dir, name)
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    task = Task.from_dict(json.load(f))
            except Exception as e:
                logger.warning(f"Skipping unreadable task file {name}: {e}")
                continue
            if task.status in ACTIVE_STATUSES:
                task.status = TaskStatus.FAILED
                task.message = "Task failed"
                task.error = INTERRUPTED_MESSAGE
                task.updated_at = datetime.now()
                self._persist(task)
                interrupted += 1
            self._tasks[task.task_id] = task
        if interrupted:
            logger.info(f"Marked {interrupted} interrupted task(s) as failed after restart")

    # ---------- public API ----------

    def create_task(self, task_type: str, metadata: Optional[Dict] = None) -> str:
        """
        Create a new task

        Args:
            task_type: Task type
            metadata: Additional metadata

        Returns:
            Task ID
        """
        task_id = str(uuid.uuid4())
        now = datetime.now()

        metadata = dict(metadata or {})
        metadata.setdefault('company_id', current_company())

        task = Task(
            task_id=task_id,
            task_type=task_type,
            status=TaskStatus.PENDING,
            created_at=now,
            updated_at=now,
            metadata=metadata
        )

        with self._task_lock:
            self._tasks[task_id] = task
            self._persist(task)

        # Opportunistically prune old finished tasks so the store doesn't grow
        # unbounded over the process lifetime.
        self.cleanup_old_tasks()

        return task_id

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get a task"""
        with self._task_lock:
            return self._tasks.get(task_id)

    def find_active_task(self, task_type: str, **metadata) -> Optional[Task]:
        """Return a pending/processing task of ``task_type`` whose metadata
        contains all of ``metadata``, or None."""
        with self._task_lock:
            for task in self._tasks.values():
                if task.task_type != task_type or task.status not in ACTIVE_STATUSES:
                    continue
                if all(task.metadata.get(k) == v for k, v in metadata.items()):
                    return task
        return None

    def update_task(
        self,
        task_id: str,
        status: Optional[TaskStatus] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        result: Optional[Dict] = None,
        error: Optional[str] = None,
        progress_detail: Optional[Dict] = None
    ):
        """
        Update task status

        Args:
            task_id: Task ID
            status: New status
            progress: Progress
            message: Message
            result: Result
            error: Error information
            progress_detail: Detailed progress information
        """
        with self._task_lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            task.updated_at = datetime.now()
            if status is not None:
                task.status = status
            if progress is not None:
                task.progress = progress
            if message is not None:
                task.message = message
            if result is not None:
                task.result = result
            if error is not None:
                task.error = error
            if progress_detail is not None:
                task.progress_detail = progress_detail

            significant = status is not None or result is not None or error is not None
            last = self._last_persist.get(task_id, 0.0)
            if significant or time.monotonic() - last >= _PERSIST_INTERVAL_SECONDS:
                self._persist(task)

    def set_metadata(self, task_id: str, key: str, value) -> None:
        """Set one metadata entry and persist it immediately."""
        with self._task_lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            task.metadata[key] = value
            self._persist(task)

    def complete_task(self, task_id: str, result: Dict):
        """Mark task as completed"""
        self.update_task(
            task_id,
            status=TaskStatus.COMPLETED,
            progress=100,
            message="Task completed",
            result=result
        )

    def fail_task(self, task_id: str, error: str):
        """Mark task as failed"""
        self.update_task(
            task_id,
            status=TaskStatus.FAILED,
            message="Task failed",
            error=error
        )

    def list_tasks(self, task_type: Optional[str] = None) -> list:
        """List tasks"""
        with self._task_lock:
            tasks = list(self._tasks.values())
            if task_type:
                tasks = [t for t in tasks if t.task_type == task_type]
            return [t.to_dict() for t in sorted(tasks, key=lambda x: x.created_at, reverse=True)]

    def delete_task(self, task_id: str) -> bool:
        """Remove a task from memory and disk. True if it existed."""
        with self._task_lock:
            existed = self._tasks.pop(task_id, None) is not None
            self._last_persist.pop(task_id, None)
            try:
                os.remove(self._task_path(task_id))
                existed = True
            except OSError:
                pass
            return existed

    def cleanup_old_tasks(self, max_age_hours: int = 24):
        """Clean up old finished tasks (memory and disk)"""
        cutoff = datetime.now() - timedelta(hours=max_age_hours)

        with self._task_lock:
            old_ids = [
                tid for tid, task in self._tasks.items()
                if task.created_at < cutoff and task.status in [TaskStatus.COMPLETED, TaskStatus.FAILED]
            ]
            for tid in old_ids:
                del self._tasks[tid]
                self._last_persist.pop(tid, None)
                try:
                    os.remove(self._task_path(tid))
                except OSError:
                    pass
