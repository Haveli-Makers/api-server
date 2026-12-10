import asyncio
import dataclasses
import importlib
import inspect
import json
import logging
import os
import re
import shlex
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Type

import yaml

from hummingbot.client.config.config_data_types import BaseClientModel
from hummingbot.strategy.script_strategy_base import ScriptStrategyBase

from models.scripts import ScriptProcessRunRequest, ScriptRunResult, ScriptSchedule, ScriptScheduleCreate
from utils.hummingbot_scripts import get_hummingbot_script_path


SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
RUN_TIMEOUT_SECONDS = int(os.environ.get("SCRIPT_RUN_TIMEOUT_SECONDS", "240"))

logger = logging.getLogger(__name__)

_io_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="script-runner-io")


def _known_override_keys(config_class) -> set:
    """
    The keys an override may legitimately target on a config model: each field's name and
    its alias (if any), so an override keyed by alias isn't silently discarded.
    """
    keys = set()
    for name, field in getattr(config_class, "model_fields", {}).items():
        keys.add(name)
        alias = getattr(field, "alias", None)
        if alias:
            keys.add(alias)
    return keys


def _filter_overrides(config_class, overrides: Dict, script_name: str) -> Dict:
    """
    Filter a dict of config overrides to only those keys the script's config model actually defines, 
    so a scheduler-injected override (e.g. db_target) isn't passed to a script whose argparse doesn't 
    define it, which would make it exit with "unrecognized arguments". Unknown keys are logged and dropped.
    """
    if not overrides:
        return {}
    known = _known_override_keys(config_class)
    applicable = {k: v for k, v in overrides.items() if k in known}
    dropped = [k for k in overrides if k not in known]
    if dropped:
        logger.warning("Ignoring unknown config override(s) for script '%s': %s", script_name, dropped)
    return applicable


async def _run_io(func, *args):
    return await asyncio.get_running_loop().run_in_executor(_io_executor, func, *args)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _validate_name(value: str, field_name: str) -> str:
    if not value or not SAFE_NAME.match(value) or ".." in value:
        raise ValueError(f"Invalid {field_name}: {value}")
    return value[:-3] if value.endswith(".py") else value


def _json_default(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return str(value)


def _interval_delta(value: int, unit: str) -> timedelta:
    if unit == "seconds":
        return timedelta(seconds=value)
    if unit == "minutes":
        return timedelta(minutes=value)
    if unit == "hours":
        return timedelta(hours=value)
    if unit == "weeks":
        return timedelta(weeks=value)
    raise ValueError(f"Unsupported interval unit: {unit}")


def resolve_scheduled_db_target() -> str:
    return "production" if os.environ.get("DEPLOYMENT_ENV", "").strip().lower() == "production" else "local"


class HummingbotSDKScriptBackend:
    """Adapter boundary for the external hummingbot-sdk script runner."""

    async def run(self, request: ScriptProcessRunRequest, config_overrides: Optional[Dict] = None) -> Optional[ScriptRunResult]:
        try:
            from hummingbot_sdk.scripts import run_script  # type: ignore
        except ImportError:
            return None

        started_at = _utc_now()
        run_id = str(uuid.uuid4())
        try:
            maybe_result = run_script(
                strategy_name=request.strategy_name,
                config_name=request.config_name,
                account_name=request.account_name,
                verbose=request.verbose,
                extra_args=request.extra_args,
            )
            if asyncio.iscoroutine(maybe_result):
                maybe_result = await maybe_result
            output = maybe_result if isinstance(maybe_result, str) else json.dumps(maybe_result, default=str)
            status = "success"
            return_code = 0
        except Exception as exc:
            output = str(exc)
            status = "failed"
            return_code = 1

        return ScriptRunResult(
            run_id=run_id,
            strategy_name=request.strategy_name,
            config_name=request.config_name,
            account_name=request.account_name,
            started_at=started_at,
            completed_at=_utc_now(),
            status=status,
            output=output,
            return_code=return_code,
        )


class LocalProcessScriptBackend:
    """Runs scripts from the imported Hummingbot source until hummingbot-sdk provides the runner."""

    def __init__(self, bots_path: str = "bots"):
        self.bots_path = Path(bots_path)

    def _script_path(self, strategy_name: str) -> Path:
        return get_hummingbot_script_path(strategy_name)

    def _config_arg(self, config_name: str) -> str:
        candidates = [
            self.bots_path / "conf" / "scripts" / f"{config_name}.yml",
            self.bots_path / "conf" / "scripts" / f"{config_name}.json",
            self.bots_path / "conf" / f"{config_name}.yml",
            self.bots_path / "conf" / f"{config_name}.json",
            self.bots_path / f"{config_name}.yml",
            self.bots_path / f"{config_name}.json",
        ]
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                return os.path.relpath(candidate, self.bots_path)
        return config_name

    @staticmethod
    def _try_get_config_class(strategy_name: str):
        """
        Best-effort load of a script's config model so overrides can be filtered to flags
        the script's argparse actually accepts. Returns None if the module/config class
        can't be imported (the subprocess may still run it from source).
        """
        normalized = strategy_name.removesuffix(".py").replace("-", "_")
        for module_name in (f"hummingbot.scripts.{normalized}", f"bots.scripts.{normalized}"):
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                continue
            for _, cls in inspect.getmembers(module, inspect.isclass):
                if (cls.__module__ == module.__name__ and issubclass(cls, BaseClientModel)
                        and cls is not BaseClientModel):
                    return cls
        return None

    def _override_flags(self, strategy_name: str, config_overrides: Optional[Dict]) -> List[tuple]:
        """
        Turn config overrides into (flag, value) pairs, keeping only fields the script
        accepts so a scheduler-injected override (e.g. db_target) isn't passed to a script
        whose argparse doesn't define it, which would make it exit with
        "unrecognized arguments".
        """
        if not config_overrides:
            return []
        config_class = self._try_get_config_class(strategy_name)
        if config_class is not None:
            applicable = _filter_overrides(config_class, config_overrides, strategy_name)
        else:
            logger.warning(
                "Could not load a config class for script '%s'; dropping override(s): %s",
                strategy_name, list(config_overrides),
            )
            applicable = {}
        return [(f"--{key}", str(value)) for key, value in applicable.items()]

    async def run(self, request: ScriptProcessRunRequest, config_overrides: Optional[Dict] = None) -> ScriptRunResult:
        started_at = _utc_now()
        run_id = str(uuid.uuid4())
        script_path = self._script_path(request.strategy_name)
        cmd = [sys.executable, str(script_path)]
        if request.account_name:
            cmd.extend(["--account", request.account_name])
        if request.config_name:
            cmd.extend(["--config", self._config_arg(request.config_name)])
        if request.verbose:
            cmd.append("-vd")
        extra_tokens = shlex.split(request.extra_args) if request.extra_args else []
        for flag, value in self._override_flags(request.strategy_name, config_overrides):
            if flag not in cmd and flag not in extra_tokens:
                cmd.extend([flag, value])
        cmd.extend(extra_tokens)
        if "--once" not in cmd:
            cmd.append("--once")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.bots_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        output = "\n".join(
            part.decode("utf-8", errors="replace").strip()
            for part in [stdout, stderr]
            if part
        )
        return ScriptRunResult(
            run_id=run_id,
            strategy_name=request.strategy_name,
            config_name=request.config_name,
            account_name=request.account_name,
            started_at=started_at,
            completed_at=_utc_now(),
            status="success" if proc.returncode == 0 else "failed",
            output=output,
            return_code=proc.returncode,
        )


class ImportableScriptBackend:
    """Runs importable Hummingbot scripts in-process using their config model."""

    def __init__(self, bots_path: str = "bots"):
        self.bots_path = Path(bots_path)

    @staticmethod
    def _normalize_script_name(script_name: str) -> str:
        return script_name.removesuffix(".py").replace("-", "_")

    def _load_script_module(self, script_name: str):
        normalized_script_name = self._normalize_script_name(script_name)
        module_names = [
            f"hummingbot.scripts.{normalized_script_name}",
            f"bots.scripts.{normalized_script_name}",
        ]
        last_error = None
        for module_name in module_names:
            try:
                return importlib.import_module(module_name)
            except ModuleNotFoundError as exc:
                last_error = exc
        raise FileNotFoundError(f"Script '{script_name}' not found ({last_error})")

    @staticmethod
    def _get_config_class(script_module) -> Type[BaseClientModel]:
        for _, cls in inspect.getmembers(script_module, inspect.isclass):
            if cls.__module__ == script_module.__name__ and issubclass(cls, BaseClientModel) and cls is not BaseClientModel:
                return cls
        raise ValueError(f"Script configuration class for '{script_module.__name__}' not found")

    @staticmethod
    def _get_strategy_class(script_module):
        for _, cls in inspect.getmembers(script_module, inspect.isclass):
            if cls.__module__ == script_module.__name__ and issubclass(cls, ScriptStrategyBase) and cls is not ScriptStrategyBase:
                return cls
        for _, cls in inspect.getmembers(script_module, inspect.isclass):
            if cls.__module__ != script_module.__name__:
                continue
            if cls.__name__.lower().endswith("config"):
                continue
            if any(hasattr(cls, method_name) for method_name in ("run_once", "fetch_and_store_spread")):
                return cls
        raise ValueError(f"Runnable script class for '{script_module.__name__}' not found")

    @staticmethod
    def _instantiate_strategy(strategy_class: Type, config: BaseClientModel):
        params = inspect.signature(strategy_class.__init__).parameters
        kwargs = {}
        if "config" in params:
            kwargs["config"] = config
        if "connectors" in params:
            kwargs["connectors"] = {}
        return strategy_class(**kwargs)

    def _config_path(self, config_name: str) -> Path:
        candidates = [
            self.bots_path / "conf" / "scripts" / f"{config_name}.yml",
            self.bots_path / "conf" / "scripts" / f"{config_name}.yaml",
            self.bots_path / "conf" / "scripts" / f"{config_name}.json",
            self.bots_path / "conf" / f"{config_name}.yml",
            self.bots_path / "conf" / f"{config_name}.yaml",
            self.bots_path / "conf" / f"{config_name}.json",
        ]
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                return candidate
        raise FileNotFoundError(f"Config '{config_name}' not found")

    def _load_config(self, config_name: Optional[str]) -> Dict:
        if not config_name:
            return {}
        config_path = self._config_path(config_name)
        if config_path.suffix.lower() == ".json":
            return json.loads(config_path.read_text(encoding="utf-8"))
        return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}

    @staticmethod
    async def _run_script_once(script_instance):
        for method_name in ("run_once", "fetch_and_store_spread"):
            method = getattr(script_instance, method_name, None)
            if callable(method):
                result = method()
                if inspect.isawaitable(result):
                    return await result
                return result
        raise ValueError("Script does not expose run_once or fetch_and_store_spread")

    async def run(self, request: ScriptProcessRunRequest, config_overrides: Optional[Dict] = None) -> Optional[ScriptRunResult]:
        started_at = _utc_now()
        run_id = str(uuid.uuid4())
        try:
            script_module = self._load_script_module(request.strategy_name)
            config_class = self._get_config_class(script_module)
            strategy_class = self._get_strategy_class(script_module)
        except (FileNotFoundError, ValueError, ImportError):
            return None
        try:
            config_data = self._load_config(request.config_name)
            if config_overrides:
                applicable = _filter_overrides(config_class, config_overrides, request.strategy_name)
                config_data = {**config_data, **applicable}
            config = config_class(**config_data)
            script = self._instantiate_strategy(strategy_class, config)
            result = await self._run_script_once(script)
            status = "success"
            return_code = 0
            output = json.dumps(result, default=_json_default)
        except Exception as exc:
            status = "failed"
            return_code = 1
            output = str(exc)

        return ScriptRunResult(
            run_id=run_id,
            strategy_name=request.strategy_name,
            config_name=request.config_name,
            account_name=request.account_name,
            started_at=started_at,
            completed_at=_utc_now(),
            status=status,
            output=output,
            return_code=return_code,
        )


class ScriptRunnerService:
    def __init__(self, storage_path: str = "bots/script_scheduler"):
        self.storage_path = Path(storage_path)
        self.schedules_file = self.storage_path / "schedules.json"
        self.history_path = self.storage_path / "history"
        self.sdk_backend = HummingbotSDKScriptBackend()
        self.importable_backend = ImportableScriptBackend()
        self.local_backend = LocalProcessScriptBackend()
        self._schedules: Dict[str, ScriptSchedule] = {}
        self._running_schedule_ids: set[str] = set()
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    async def start(self):
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self.history_path.mkdir(parents=True, exist_ok=True)
        await self._load_schedules()
        self._task = asyncio.create_task(self._scheduler_loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._save_schedules()

    async def run_instant(
        self, request: ScriptProcessRunRequest, config_overrides: Optional[Dict] = None
    ) -> ScriptRunResult:
        request.strategy_name = _validate_name(request.strategy_name, "strategy_name")
        if request.config_name:
            request.config_name = _validate_name(request.config_name, "config_name")
        sdk_result = await self.sdk_backend.run(request, config_overrides)
        if sdk_result is not None:
            return sdk_result
        importable_result = await self.importable_backend.run(request, config_overrides)
        if importable_result is not None:
            return importable_result
        return await self.local_backend.run(request, config_overrides)

    async def create_schedule(self, request: ScriptScheduleCreate) -> ScriptSchedule:
        request.strategy_name = _validate_name(request.strategy_name, "strategy_name")
        if request.config_name:
            request.config_name = _validate_name(request.config_name, "config_name")
        async with self._lock:
            name_taken = any(
                existing.name.strip().lower() == request.name.strip().lower()
                for existing in self._schedules.values()
            )
        if name_taken:
            raise ValueError(f"A schedule named '{request.name}' already exists")
        schedule = ScriptSchedule(
            id=str(uuid.uuid4()),
            created_at=_utc_now(),
            next_run_at=_utc_now() + _interval_delta(request.interval_value, request.interval_unit),
            **request.model_dump(),
        )
        async with self._lock:
            self._schedules[schedule.id] = schedule
            await self._save_schedules()
        return schedule

    async def list_schedules(self) -> List[ScriptSchedule]:
        async with self._lock:
            return sorted(self._schedules.values(), key=lambda item: item.created_at, reverse=True)

    async def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> ScriptSchedule:
        async with self._lock:
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            schedule.enabled = enabled
            await self._save_schedules()
            return schedule

    async def delete_schedule(self, schedule_id: str) -> Dict[str, str]:
        async with self._lock:
            if schedule_id not in self._schedules:
                raise KeyError(schedule_id)
            del self._schedules[schedule_id]
            await self._save_schedules()
        return {"message": f"Schedule '{schedule_id}' deleted"}

    async def run_schedule_now(self, schedule_id: str) -> ScriptRunResult:
        async with self._lock:
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule_id in self._running_schedule_ids:
                raise ValueError(f"Schedule '{schedule_id}' is already running")
            self._running_schedule_ids.add(schedule_id)
        return await self._run_schedule(schedule)

    async def get_history(self, schedule_id: str, limit: int = 50) -> List[ScriptRunResult]:
        history_file = self.history_path / f"{schedule_id}.json"
        if not history_file.exists():
            return []
        data = json.loads(history_file.read_text(encoding="utf-8"))
        return [ScriptRunResult(**item) for item in data[-limit:]][::-1]

    async def _scheduler_loop(self):
        while True:
            now = _utc_now()
            schedules = await self.list_schedules()
            for schedule in schedules:
                if schedule.enabled and schedule.next_run_at <= now and schedule.id not in self._running_schedule_ids:
                    self._running_schedule_ids.add(schedule.id)
                    asyncio.create_task(self._run_schedule(schedule))
            await asyncio.sleep(1)

    async def _run_schedule(self, schedule: ScriptSchedule) -> ScriptRunResult:
        try:
            started_at = _utc_now()
            request = ScriptProcessRunRequest(
                strategy_name=schedule.strategy_name,
                config_name=schedule.config_name,
                account_name=schedule.account_name,
                verbose=schedule.verbose,
                extra_args=schedule.extra_args,
            )
            try:
                result = await asyncio.wait_for(
                    self.run_instant(
                        request, config_overrides={"db_target": resolve_scheduled_db_target()}
                    ),
                    timeout=RUN_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                status = "timeout" if isinstance(exc, asyncio.TimeoutError) else "failed"
                output = (
                    f"Run exceeded {RUN_TIMEOUT_SECONDS}s and was abandoned"
                    if isinstance(exc, asyncio.TimeoutError)
                    else str(exc)
                )
                result = ScriptRunResult(
                    run_id=str(uuid.uuid4()),
                    strategy_name=schedule.strategy_name,
                    config_name=schedule.config_name,
                    account_name=schedule.account_name,
                    started_at=started_at,
                    completed_at=_utc_now(),
                    status=status,
                    output=output,
                    return_code=1,
                )
            await self._append_history(schedule.id, result)
            async with self._lock:
                current = self._schedules.get(schedule.id)
                if current:
                    interval = _interval_delta(current.interval_value, current.interval_unit)
                    current.last_run_at = current.next_run_at
                    next_run = current.next_run_at + interval
                    now = _utc_now()
                    while next_run <= now:
                        next_run += interval
                    current.next_run_at = next_run
                    await self._save_schedules()
            return result
        finally:
            self._running_schedule_ids.discard(schedule.id)

    async def _append_history(self, schedule_id: str, result: ScriptRunResult):
        await _run_io(self._append_history_sync, schedule_id, result)

    def _append_history_sync(self, schedule_id: str, result: ScriptRunResult):
        history_file = self.history_path / f"{schedule_id}.json"
        data = []
        if history_file.exists():
            data = json.loads(history_file.read_text(encoding="utf-8"))
        data.append(result.model_dump(mode="json"))
        history_file.write_text(json.dumps(data[-50:], indent=2), encoding="utf-8")

    async def _load_schedules(self):
        if not self.schedules_file.exists():
            self._schedules = {}
            return
        data = json.loads(self.schedules_file.read_text(encoding="utf-8"))
        self._schedules = {item["id"]: ScriptSchedule(**item) for item in data}

    async def _save_schedules(self):
        payload = [schedule.model_dump(mode="json") for schedule in self._schedules.values()]
        await _run_io(self._save_schedules_sync, payload)

    def _save_schedules_sync(self, payload: List[Dict]):
        self.storage_path.mkdir(parents=True, exist_ok=True)
        self.schedules_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
