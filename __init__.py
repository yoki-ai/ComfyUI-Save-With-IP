import contextvars
from datetime import datetime, timezone
import json
import logging
import os
import sys

from aiohttp import web

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

_log = logging.getLogger("ComfyUI-Save-With-IP")
_current_ip = contextvars.ContextVar("comfyui_save_with_ip", default="")

_PROMPT_PATHS = {"/prompt", "/api/prompt"}
_PROMPT_LOG_PATH = os.path.join(os.path.dirname(__file__), "log.log")
_original_get_save_image_path = None
_original_execute_async = None


def _client_ip(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    ip = forwarded.split(",")[0].strip() if forwarded else ""
    if not ip:
        remote = request.remote
        ip = remote.strip() if isinstance(remote, str) else ""
    if ip.startswith("[") and ip.endswith("]"):
        ip = ip[1:-1]
    if ip == "::1":
        ip = "127.0.0.1"
    ip = ip.replace(":", "_")
    return ip or "unknown"


def _prefix_basename(filename_prefix: str, ip: str) -> str:
    normalized = filename_prefix.replace("\\", "/")
    folder, _, name = normalized.rpartition("/")
    if name == ip or name.startswith(ip + "_"):
        return filename_prefix
    prefixed = f"{ip}_{name}" if name else ip
    if folder:
        return f"{folder}/{prefixed}"
    return prefixed


def _is_temp_dir(output_dir, folder_paths) -> bool:
    try:
        temp_dir = os.path.abspath(folder_paths.get_temp_directory())
        target = os.path.abspath(output_dir)
        return os.path.commonpath([temp_dir, target]) == temp_dir
    except (OSError, ValueError):
        return False


def _patched_get_save_image_path(filename_prefix, output_dir, image_width=0, image_height=0):
    ip = _current_ip.get()
    if ip and isinstance(filename_prefix, str):
        import folder_paths
        if not _is_temp_dir(output_dir, folder_paths):
            filename_prefix = _prefix_basename(filename_prefix, ip)
    return _original_get_save_image_path(filename_prefix, output_dir, image_width, image_height)


def _rebind_save_path(original, wrapped):
    own = sys.modules.get(__name__)
    for module in list(sys.modules.values()):
        if module is None or module is own:
            continue
        try:
            namespace = vars(module)
        except TypeError:
            continue
        for name, value in list(namespace.items()):
            if value is original:
                try:
                    setattr(module, name, wrapped)
                except (AttributeError, TypeError):
                    pass


def _patch_save_path():
    global _original_get_save_image_path
    import folder_paths

    current = folder_paths.get_save_image_path
    if current is _patched_get_save_image_path:
        return
    _original_get_save_image_path = current
    folder_paths.get_save_image_path = _patched_get_save_image_path
    _rebind_save_path(current, _patched_get_save_image_path)
    _log.info("Save path hook installed.")


async def _execute_async(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
    if extra_data is None:
        extra_data = {}
    if execute_outputs is None:
        execute_outputs = []
    ip = extra_data.get("client_ip") if isinstance(extra_data, dict) else ""
    if not isinstance(ip, str):
        ip = ""
    token = _current_ip.set(ip)
    try:
        return await _original_execute_async(self, prompt, prompt_id, extra_data, execute_outputs)
    finally:
        _current_ip.reset(token)


def _patch_executor():
    global _original_execute_async
    import execution

    current = execution.PromptExecutor.execute_async
    if current is _execute_async:
        return
    _original_execute_async = current
    execution.PromptExecutor.execute_async = _execute_async
    _log.info("Prompt executor hook installed.")


@web.middleware
async def save_with_ip(request: web.Request, handler):
    path = request.path.rstrip("/") or "/"
    if request.method != "POST" or path not in _PROMPT_PATHS:
        return await handler(request)

    raw = await request.read()
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return await handler(request)
    if not isinstance(payload, dict):
        return await handler(request)

    extra_data = payload.get("extra_data")
    if not isinstance(extra_data, dict):
        extra_data = {}
        payload["extra_data"] = extra_data
    client_ip = _client_ip(request)
    extra_data["client_ip"] = client_ip
    request._read_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    _log.info("Attached client IP %s", client_ip)
    response = await handler(request)
    if isinstance(response, web.Response) and 200 <= response.status < 300 and response.body:
        try:
            result = json.loads(response.body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return response
        prompt_id = result.get("prompt_id") if isinstance(result, dict) else None
        if isinstance(prompt_id, str) and prompt_id:
            entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "prompt_id": prompt_id, "client_ip": client_ip}
            try:
                with open(_PROMPT_LOG_PATH, "a", encoding="utf-8") as log_file:
                    log_file.write(json.dumps(entry) + "\n")
            except OSError as exc:
                _log.warning("Could not append task log: %s", exc)
    return response


def _mount_middleware():
    from server import PromptServer

    instance = getattr(PromptServer, "instance", None)
    app = getattr(instance, "app", None) if instance is not None else None
    if app is None:
        _log.warning("PromptServer.instance.app is not ready; save-with-ip middleware was not installed.")
        return
    if save_with_ip in app.middlewares:
        return
    app.middlewares.append(save_with_ip)
    _log.info("Save-with-IP middleware mounted.")


def _install():
    _patch_save_path()
    _patch_executor()
    _mount_middleware()


try:
    _install()
except Exception as exc:
    _log.warning("Save-with-IP failed to load: %s", exc)
