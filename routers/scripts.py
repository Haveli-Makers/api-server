import importlib
import inspect
import json
import logging
import uuid
from collections.abc import Iterable
from enum import Enum
from typing import Any, Dict, List, Optional, Type

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from starlette import status

from deps import get_script_runner_service
from models import (
    Script,
    ScriptProcessRunRequest,
    ScriptRunRequest,
    ScriptJob,
    ScriptJobRequest,
    ScriptRunResult,
    ScriptSchedule,
    ScriptScheduleCreate,
    ScriptScheduleHistory,
    ScriptScheduleNotifications,
    ScriptScheduleToggle,
)
from services.script_jobs import JobFinishedError, JobLimitError, JobNotFoundError
from services.script_runner import ScriptRunnerService
from utils.file_system import fs_util
from utils.hummingbot_scripts import (
    get_hummingbot_bundled_scripts_path,
    get_hummingbot_script_path,
    get_hummingbot_scripts_path,
)
from hummingbot.client.config.config_data_types import BaseClientModel
from hummingbot.strategy.script_strategy_base import ScriptStrategyBase


router = APIRouter(tags=["Scripts"], prefix="/scripts")

logger = logging.getLogger(__name__)


def _normalize_script_name(script_name: str) -> str:
    return script_name.removesuffix(".py").replace("-", "_")


def _load_script_module(script_name: str):
    normalized_script_name = _normalize_script_name(script_name)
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

    raise HTTPException(
        status_code=404,
        detail=f"Script '{script_name}' not found ({last_error})",
    )


def _get_script_config_class(script_module) -> Optional[Type[BaseClientModel]]:
    for _, cls in inspect.getmembers(script_module, inspect.isclass):
        if cls.__module__ == script_module.__name__ and issubclass(cls, BaseClientModel) and cls is not BaseClientModel:
            return cls
    return None


def _get_script_strategy_class(script_module):
    strategy_classes = []
    for _, cls in inspect.getmembers(script_module, inspect.isclass):
        if cls.__module__ != script_module.__name__:
            continue
        if inspect.isclass(cls) and issubclass(cls, ScriptStrategyBase) and cls is not ScriptStrategyBase:
            strategy_classes.append(cls)

    if strategy_classes:
        return strategy_classes[0]

    for _, cls in inspect.getmembers(script_module, inspect.isclass):
        if cls.__module__ != script_module.__name__:
            continue
        if cls.__name__.lower().endswith("config"):
            continue
        if any(hasattr(cls, method_name) for method_name in ("fetch_and_store_spread", "run_once", "on_tick")):
            return cls

    return None


def _serialize_field_prompt(prompt: Any) -> Optional[str]:
    if prompt is None:
        return None
    if callable(prompt):
        try:
            return str(prompt(None))
        except TypeError:
            return None
    return str(prompt)


def _coerce_condition_value(value: Any) -> Any:
    """
    Make a visible_when comparison value match what the dashboard compares against.
    """
    if isinstance(value, Enum):
        return value.value
    return value


def _normalize_visible_when(
    config_class: Type[BaseClientModel], field_name: str, visible_when: Any
) -> Optional[Dict[str, List[Any]]]:
    """
    Normalize a field's visible_when condition into {other_field: [values]}.
    """
    if not isinstance(visible_when, dict):
        logger.warning(
            "Ignoring unsupported visible_when on %s.%s: expected a dict, got %s",
            config_class.__name__, field_name, type(visible_when).__name__,
        )
        return None

    normalized: Dict[str, List[Any]] = {}
    for other_field, values in visible_when.items():
        if other_field not in config_class.model_fields:
            logger.warning(
                "visible_when on %s.%s references unknown field '%s'; skipping condition",
                config_class.__name__, field_name, other_field,
            )
            continue
        if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
            value_list = [values]
        else:
            value_list = list(values)
        normalized[other_field] = [_coerce_condition_value(v) for v in value_list]
    return normalized or None


def _build_config_template(config_class: Type[BaseClientModel]) -> Dict[str, Dict[str, Any]]:
    template = {}
    required_fields = set()
    try:
        required_fields = set(config_class.model_json_schema().get("required", []))
    except Exception:
        required_fields = set()

    for field_name, field in config_class.model_fields.items():
        extra = field.json_schema_extra or {}
        default_factory = getattr(field, "default_factory", None)
        if callable(default_factory):
            default_value = default_factory()
        else:
            default_value = None if field.is_required() else field.default
        field_info = {
            "default": default_value,
            "required": field_name in required_fields,
            "annotation": str(field.annotation),
        }
        if field.description:
            field_info["description"] = field.description
        prompt = _serialize_field_prompt(extra.get("prompt"))
        if prompt:
            field_info["prompt"] = prompt

        show_on_dashboard = extra.get("show_on_dashboard")
        if show_on_dashboard is not None:
            field_info["show_on_dashboard"] = show_on_dashboard
            
        visible_when = extra.get("visible_when")
        if visible_when is not None:
            normalized = _normalize_visible_when(config_class, field_name, visible_when)
            if normalized:
                field_info["visible_when"] = normalized

        input_type = extra.get("input_type")
        options = extra.get("options")
        if input_type in ("select", "multiselect") and isinstance(options, (list, tuple)):
            field_info["input_type"] = input_type
            field_info["options"] = list(options)
        elif input_type == "emails":
            # Recipients of the result email; the dashboard sends them as the run's notify_emails.
            field_info["input_type"] = input_type
        template[field_name] = field_info

    return json.loads(json.dumps(template, default=str))


def _instantiate_strategy(strategy_class: type, config: BaseClientModel):
    params = inspect.signature(strategy_class.__init__).parameters
    kwargs = {}
    if "config" in params:
        kwargs["config"] = config
    if "connectors" in params:
        kwargs["connectors"] = {}
    return strategy_class(**kwargs)


async def _run_script_once(script_instance):
    for method_name in ("run_once", "fetch_and_store_spread"):
        method = getattr(script_instance, method_name, None)
        if callable(method):
            result = method()
            if inspect.isawaitable(result):
                return await result
            return result

    raise HTTPException(
        status_code=400,
        detail="Script does not expose a supported one-shot run method",
    )

def _list_files_safe(directory: str) -> List[str]:
    try:
        return fs_util.list_files(directory)
    except FileNotFoundError:
        return []


@router.get("/", response_model=List[str])
async def list_scripts():
    """
    List scripts bundled in the imported hummingbot.scripts package.

    Returns:
        List of script names (without .py extension)
    """
    try:
        scripts_path = get_hummingbot_bundled_scripts_path()
    except FileNotFoundError:
        return []
    return sorted(
        f.stem for f in scripts_path.glob("*.py") if f.name != "__init__.py"
    )


@router.post("/runs/instant", response_model=ScriptRunResult)
async def run_script_instant(
    request: ScriptProcessRunRequest,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Run a strategy script immediately and return its output without storing history.
    """
    try:
        return await script_runner.run_instant(request, config_overrides={"db_target": "local"})
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/notifications/status")
async def get_script_notifications_status(
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Whether the API can email script results (SMTP configured in the API's environment).
    """
    return {"email_configured": script_runner.email.configured}


@router.post("/jobs", response_model=ScriptJob, status_code=status.HTTP_202_ACCEPTED)
async def submit_script_job(
    request: ScriptJobRequest,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Start a script run in the background and return its job at once; poll GET /scripts/jobs/{job_id}.

    The config is validated before the job is accepted (404 unknown script, 422 invalid config,
    400 config rejected by the script or invalid email recipients). If an identical job is already
    queued or running, that job is returned with deduplicated=true (and any new email recipients
    added to it) instead of starting another one.
    """
    if not request.config:
        raise HTTPException(
            status_code=400,
            detail=f"A config is required; see GET /scripts/{request.script_name}/config/template",
        )
    try:
        recipients = script_runner.validate_notify_emails(request.notify_emails)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        return await script_runner.jobs.submit(request.script_name, dict(request.config), recipients)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": "Invalid script config", "errors": json.loads(exc.json())},
        )
    except JobLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=f"Script '{request.script_name}' could not start: {exc}")


@router.get("/jobs", response_model=List[ScriptJob])
async def list_script_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Most recent script jobs first, without their results.
    """
    return await script_runner.jobs.list(limit)


@router.get("/jobs/{job_id}", response_model=ScriptJob)
async def get_script_job(
    job_id: str,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    A script job's status, and its result once it succeeded.
    """
    try:
        return await script_runner.jobs.get(job_id)
    except JobNotFoundError:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")


@router.post("/jobs/{job_id}/cancel", response_model=ScriptJob)
async def cancel_script_job(
    job_id: str,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Cancel a queued or running script job.
    """
    try:
        return await script_runner.jobs.cancel(job_id)
    except JobNotFoundError:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    except JobFinishedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/schedules/", response_model=ScriptSchedule, status_code=status.HTTP_201_CREATED)
async def create_script_schedule(
    request: ScriptScheduleCreate,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Create a recurring script schedule.
    """
    try:
        return await script_runner.create_schedule(request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/schedules/", response_model=List[ScriptSchedule])
async def list_script_schedules(
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    List recurring script schedules.
    """
    return await script_runner.list_schedules()


@router.delete("/schedules/{schedule_id}")
async def delete_script_schedule(
    schedule_id: str,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Delete a recurring script schedule.
    """
    try:
        return await script_runner.delete_schedule(schedule_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")


@router.post("/schedules/{schedule_id}/enabled", response_model=ScriptSchedule)
async def set_script_schedule_enabled(
    schedule_id: str,
    request: ScriptScheduleToggle,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Pause (enabled=False) or resume (enabled=True) a recurring script schedule.
    """
    try:
        return await script_runner.set_schedule_enabled(schedule_id, request.enabled)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")

@router.post(
    "/run",
    responses={
        400: {"description": "Invalid script run request or script initialization failure"},
        404: {"description": "Script, config class, or runnable class not found"},
        422: {"description": "Invalid script configuration"},
        500: {"description": "Script execution failed (see server logs; a run_id is returned)"},
    },
)
async def run_script(
    request: ScriptRunRequest,
):
    script_module = _load_script_module(request.script_name)
    config_class = _get_script_config_class(script_module)
    if config_class is None:
        raise HTTPException(
            status_code=404,
            detail=f"Script configuration class for '{request.script_name}' not found",
        )

    config_template = _build_config_template(config_class)
    if not request.config:
        return {
            "status": "requires_config",
            "script_name": _normalize_script_name(request.script_name),
            "config": config_template,
        }

    run_config = dict(request.config)
    if "db_target" in config_class.model_fields:
        run_config["db_target"] = "local"

    try:
        config = config_class(**run_config)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Invalid script config",
                "errors": exc.errors(),
                "config": config_template,
            },
        )
    strategy_class = _get_script_strategy_class(script_module)
    if strategy_class is None:
        raise HTTPException(
            status_code=404,
            detail=f"Runnable script class for '{request.script_name}' not found",
        )

    normalized_script_name = _normalize_script_name(request.script_name)
    try:
        script = _instantiate_strategy(strategy_class, config)
    except (ValueError, KeyError) as exc:
        logger.warning("Script %s initialisation failed: %s", normalized_script_name, exc)
        raise HTTPException(
            status_code=400,
            detail=f"Script '{normalized_script_name}' could not be initialised: {exc}",
        ) from exc

    run_id = uuid.uuid4().hex
    try:
        result = await _run_script_once(script)
    except HTTPException:
        raise
    except ValueError as exc:
        # Scripts raise ValueError for input they can't act on (e.g. a quote asset no selected
        # exchange lists); return their message so the user can fix the selection.
        logger.warning("Script %s rejected its input (run_id=%s): %s", normalized_script_name, run_id, exc)
        raise HTTPException(
            status_code=400,
            detail=f"Script '{normalized_script_name}' could not run: {exc}",
        ) from exc
    except Exception as exc:
        logger.exception("Script %s failed (run_id=%s)", normalized_script_name, run_id)
        raise HTTPException(
            status_code=500,
            detail=f"Script '{normalized_script_name}' failed (run_id={run_id}). "
                   f"See server logs for details.",
        ) from exc

    return {
        "status": "success",
        "script_name": normalized_script_name,
        "config": config.model_dump(),
        "result": result,
    }

@router.post("/schedules/{schedule_id}/run", response_model=ScriptRunResult)
async def run_script_schedule_now(
    schedule_id: str,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Trigger a scheduled script immediately and store the output in its history.
    """
    try:
        return await script_runner.run_schedule_now(schedule_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/schedules/{schedule_id}/notifications", response_model=ScriptSchedule)
async def set_script_schedule_notifications(
    schedule_id: str,
    request: ScriptScheduleNotifications,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Set who receives a schedule's result emails; an empty list turns them off.
    """
    try:
        return await script_runner.set_schedule_notify_emails(schedule_id, request.notify_emails)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/schedules/{schedule_id}/start", status_code=status.HTTP_202_ACCEPTED)
async def start_script_schedule_now(
    schedule_id: str,
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Trigger a scheduled script now without waiting for it; the result is added to its history.
    """
    try:
        return await script_runner.start_schedule_now(schedule_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/schedules/{schedule_id}/history", response_model=ScriptScheduleHistory)
async def get_script_schedule_history(
    schedule_id: str,
    limit: int = Query(default=50, ge=1, le=50),
    script_runner: ScriptRunnerService = Depends(get_script_runner_service),
):
    """
    Return up to the latest 50 outputs for a scheduled script.
    """
    schedules = await script_runner.list_schedules()
    if not any(schedule.id == schedule_id for schedule in schedules):
        raise HTTPException(status_code=404, detail=f"Schedule '{schedule_id}' not found")
    return ScriptScheduleHistory(schedule_id=schedule_id, runs=await script_runner.get_history(schedule_id, limit))


# Script Configuration endpoints (must come before script name routes)
@router.get("/configs/", response_model=List[Dict])
async def list_script_configs():
    """
    List all script configurations with metadata.
    
    Returns:
        List of script configuration objects with name, script_file_name, and other metadata
    """
    try:
        config_files = [
            *[("conf/scripts", f) for f in _list_files_safe("conf/scripts") if f.endswith((".yml", ".json"))],
            *[("conf", f) for f in _list_files_safe("conf") if f.endswith((".yml", ".json"))],
        ]
        configs = []
        
        for config_directory, config_file in config_files:
            config_name = config_file.rsplit(".", 1)[0]
            try:
                if config_file.endswith(".json"):
                    config = json.loads(fs_util.read_file(f"{config_directory}/{config_file}"))
                else:
                    config = fs_util.read_yaml_file(f"{config_directory}/{config_file}")
                configs.append({
                    "config_name": config_name,
                    "script_file_name": config.get("script_file_name", "unknown"),
                    "controllers_config": config.get("controllers_config", []),
                    "candles_config": config.get("candles_config", []),
                    "markets": config.get("markets", {})
                })
            except Exception as e:
                # If config is malformed, still include it with basic info
                configs.append({
                    "config_name": config_name,
                    "script_file_name": "error",
                    "error": str(e)
                })
        
        return configs
    except FileNotFoundError:
        return []


@router.get("/configs/{config_name}", response_model=Dict)
async def get_script_config(config_name: str):
    """
    Get script configuration by config name.
    
    Args:
        config_name: Name of the configuration file to retrieve
        
    Returns:
        Dictionary with script configuration
        
    Raises:
        HTTPException: 404 if configuration not found
    """
    try:
        config = fs_util.read_yaml_file(f"conf/scripts/{config_name}.yml")
        return config
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Configuration '{config_name}' not found")


@router.post("/configs/{config_name}", status_code=status.HTTP_201_CREATED)
async def create_or_update_script_config(config_name: str, config: Dict):
    """
    Create or update script configuration.
    
    Args:
        config_name: Name of the configuration file
        config: Configuration dictionary to save
        
    Returns:
        Success message when configuration is saved
        
    Raises:
        HTTPException: 400 if save error occurs
    """
    try:
        yaml_content = yaml.dump(config, default_flow_style=False)
        fs_util.add_file('conf/scripts', f"{config_name}.yml", yaml_content, override=True)
        return {"message": f"Configuration '{config_name}' saved successfully"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/configs/{config_name}")
async def delete_script_config(config_name: str):
    """
    Delete script configuration.
    
    Args:
        config_name: Name of the configuration file to delete
        
    Returns:
        Success message when configuration is deleted
        
    Raises:
        HTTPException: 404 if configuration not found
    """
    try:
        fs_util.delete_file('conf/scripts', f"{config_name}.yml")
        return {"message": f"Configuration '{config_name}' deleted successfully"}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Configuration '{config_name}' not found")


@router.get("/{script_name}", response_model=Dict[str, str])
async def get_script(script_name: str):
    """
    Get script content by name.
    
    Args:
        script_name: Name of the script to retrieve
        
    Returns:
        Dictionary with script name and content
        
    Raises:
        HTTPException: 404 if script not found
    """
    try:
        content = get_hummingbot_script_path(script_name).read_text(encoding="utf-8")
        return {
            "name": script_name,
            "content": content
        }
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Script '{script_name}' not found")


@router.post("/{script_name}", status_code=status.HTTP_201_CREATED)
async def create_or_update_script(script_name: str, script: Script):
    """
    Imported Hummingbot scripts are dependency-owned and cannot be edited here.
    """
    raise HTTPException(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        detail="Scripts are provided by the imported hummingbot installation and are read-only",
    )


@router.delete("/{script_name}")
async def delete_script(script_name: str):
    """
    Imported Hummingbot scripts are dependency-owned and cannot be deleted here.
    """
    raise HTTPException(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        detail="Scripts are provided by the imported hummingbot installation and are read-only",
    )


@router.get("/{script_name}/config/template", response_model=Dict)
async def get_script_config_template(script_name: str):
    """
    Get script configuration template with default values.
    
    Args:
        script_name: Name of the script to get template for
        
    Returns:
        Dictionary with configuration template and default values
        
    Raises:
        HTTPException: 404 if script configuration class not found
    """
    try:
        config_class = fs_util.load_script_config_class(
            script_name,
            script_path=get_hummingbot_script_path(script_name),
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Script '{script_name}' not found")
    if config_class is None:
        raise HTTPException(status_code=404, detail=f"Script configuration class for '{script_name}' not found")

    return _build_config_template(config_class)
