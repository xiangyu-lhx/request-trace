#!/usr/bin/env python3
"""Trace one in-process FastAPI request through selected project modules."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextvars
import dataclasses
import functools
import html
import importlib
import inspect
import json
import logging
import os
import pkgutil
import shlex
import sys
import textwrap
import threading
import time
import traceback
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlparse


DEFAULT_EXCLUDE = [
    "fastapi",
    "starlette",
    "pydantic",
    "google",
    "google.adk",
    "google.genai",
    "asyncio",
    "typing",
    "dataclasses",
    "logging",
    "loguru",
    "structlog",
    "src.platform.observability.logging",
    "site-packages",
    "tests",
]

SENSITIVE_KEYS = (
    "token",
    "api_key",
    "secret",
    "password",
    "authorization",
    "cookie",
    "credential",
)

MAX_STRING = 2000
MAX_ITEMS = 120
MAX_LOCALS = 120
MAX_LOCAL_SNAPSHOTS = 240

_roots_var: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "request_trace_roots", default=None
)
_stack_var: contextvars.ContextVar[tuple[dict[str, Any], ...]] = contextvars.ContextVar(
    "request_trace_stack", default=()
)
_wrapped_originals: dict[int, Any] = {}
_complex_cache: dict[int, bool] = {}
_function_registry: dict[str, Any] = {}
_patch_warnings: list[str] = []
_include: tuple[str, ...] = ()
_exclude: tuple[str, ...] = ()
_capture_roots: tuple[str, ...] = ()
_call_index_lock = threading.Lock()
_call_index_counter = 0
_profile_node_var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "request_trace_profile_node", default=None
)
_frame_node_map: dict[int, tuple[Any, dict[str, Any]]] = {}
_previous_trace: Any = None

LOG_METHOD_NAMES = {
    "log",
    "debug",
    "info",
    "warning",
    "warn",
    "error",
    "exception",
    "critical",
    "setup_logging",
    "configure_logging",
    "get_logger",
}


def _repo_paths() -> tuple[Path, Path]:
    repo_root = Path(__file__).resolve().parents[1]
    app_root = repo_root / "halliday-agent-oasis"
    return repo_root, app_root


def _install_import_path() -> None:
    _, app_root = _repo_paths()
    app_root_text = str(app_root)
    if app_root_text not in sys.path:
        sys.path.insert(0, app_root_text)


def _split_csv(value: str | None, default: list[str] | None = None) -> list[str]:
    if value is None or not value.strip():
        return list(default or [])
    return [item.strip() for item in value.split(",") if item.strip()]


def _matches_prefix(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def _derive_capture_roots(include: tuple[str, ...]) -> tuple[str, ...]:
    roots: list[str] = []
    for prefix in include:
        if prefix == "src" or prefix.startswith("src."):
            root = "src"
        else:
            root = prefix
        if root and root not in roots:
            roots.append(root)
    return tuple(roots)


def _is_included_module(module_name: str) -> bool:
    return _matches_prefix(module_name, _capture_roots or _include)


def _is_excluded_module(module_name: str) -> bool:
    if "site-packages" in module_name:
        return True
    return _matches_prefix(module_name, _exclude)


def _safe_repr(value: Any, limit: int = MAX_STRING) -> str:
    try:
        text = repr(value)
    except Exception as exc:  # pragma: no cover - defensive
        text = f"<repr failed: {type(exc).__name__}>"
    if len(text) > limit:
        return text[:limit] + "...<truncated>"
    return text


def _mask_if_sensitive(key: Any, value: Any) -> Any:
    key_text = str(key).lower()
    if any(sensitive in key_text for sensitive in SENSITIVE_KEYS):
        return "***REDACTED***"
    return value


def _is_noise_key(key: Any) -> bool:
    key_text = str(key).lower()
    return key_text in {"logger", "log"} or key_text.endswith("_logger")


def safe_serialize(value: Any, depth: int = 0) -> Any:
    if depth > 5:
        return f"<{type(value).__name__}: max depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= MAX_STRING else value[:MAX_STRING] + "...<truncated>"
    if isinstance(value, bytes):
        return f"<bytes len={len(value)}>"
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    if isinstance(value, logging.Logger):
        return None
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return safe_serialize(dataclasses.asdict(value), depth + 1)
        except Exception:
            return {"type": type(value).__name__, "repr": _safe_repr(value)}
    if hasattr(value, "model_dump") and callable(value.model_dump):
        try:
            return safe_serialize(value.model_dump(mode="json"), depth + 1)
        except Exception:
            return {"type": type(value).__name__, "repr": _safe_repr(value)}
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_ITEMS:
                result["..."] = f"{len(value) - MAX_ITEMS} more items"
                break
            if _is_noise_key(key):
                continue
            result[str(key)] = safe_serialize(_mask_if_sensitive(key, item), depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        result = [safe_serialize(item, depth + 1) for item in items[:MAX_ITEMS]]
        if len(items) > MAX_ITEMS:
            result.append(f"... {len(items) - MAX_ITEMS} more items")
        return result
    module_name = type(value).__module__
    type_name = f"{module_name}.{type(value).__name__}"
    if (
        depth < 4
        and _is_included_module(module_name)
        and hasattr(value, "__dict__")
        and not isinstance(value, type)
    ):
        attrs: dict[str, Any] = {}
        try:
            raw_attrs = vars(value)
        except Exception:
            raw_attrs = {}
        for index, (key, item) in enumerate(raw_attrs.items()):
            if index >= MAX_ITEMS:
                attrs["..."] = f"{len(raw_attrs) - MAX_ITEMS} more attrs"
                break
            if str(key).startswith("_") or _is_noise_key(key):
                continue
            attrs[str(key)] = safe_serialize(_mask_if_sensitive(key, item), depth + 1)
        return {"type": type_name, "attrs": attrs, "repr": _safe_repr(value, 180)}
    if any(marker in type_name.lower() for marker in ("request", "session", "runner", "client", "model")):
        safe_fields: dict[str, Any] = {"type": type_name}
        for attr in ("app_name", "user_id", "session_id", "name", "path", "url"):
            if hasattr(value, attr):
                try:
                    safe_fields[attr] = safe_serialize(getattr(value, attr), depth + 1)
                except Exception:
                    pass
        return safe_fields
    return {"type": type_name, "repr": _safe_repr(value)}


def _serialize_call(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(func)
        bound = signature.bind_partial(*args, **kwargs)
        arguments = {
            key: value
            for key, value in bound.arguments.items()
            if not _is_noise_key(key) and not isinstance(value, logging.Logger)
        }
        return safe_serialize(arguments)
    except Exception:
        return {
            "args": safe_serialize(args),
            "kwargs": safe_serialize(kwargs),
        }


def _serialize_frame_locals(frame_locals: dict[str, Any]) -> dict[str, Any]:
    serialized: dict[str, Any] = {}
    for index, (key, value) in enumerate(frame_locals.items()):
        if index >= MAX_LOCALS:
            serialized["..."] = f"{len(frame_locals) - MAX_LOCALS} more locals"
            break
        if key.startswith("__") or key in {"args", "kwargs"} or _is_noise_key(key):
            continue
        serialized[key] = safe_serialize(_mask_if_sensitive(key, value))
    return serialized


def _node_matches_frame(node: dict[str, Any], frame: Any) -> bool:
    module_name = frame.f_globals.get("__name__", "")
    if module_name != node.get("module"):
        return False
    func_name = frame.f_code.co_name
    node_name = str(node.get("name", ""))
    return node_name == func_name or node_name.endswith("." + func_name)


def _record_local_snapshot(node: dict[str, Any], frame: Any, event: str, arg: Any) -> None:
    snapshots = node.setdefault("local_snapshots", [])
    code = frame.f_code
    snapshot = {
        "event": event,
        "lineno": frame.f_lineno,
        "function": code.co_name,
        "filename": code.co_filename,
        "locals": _serialize_frame_locals(frame.f_locals),
        "return_value": safe_serialize(arg) if event == "return" else None,
        "exception": safe_serialize(arg) if event == "exception" else None,
    }
    snapshots.append(snapshot)
    if len(snapshots) > MAX_LOCAL_SNAPSHOTS:
        del snapshots[:-MAX_LOCAL_SNAPSHOTS]


def _trace_callback(frame: Any, event: str, arg: Any) -> Any:
    try:
        if event == "call":
            node = _profile_node_var.get()
            if node is not None and _node_matches_frame(node, frame):
                _frame_node_map[id(frame)] = (frame, node)
                _record_local_snapshot(node, frame, event, arg)
                return _trace_callback
        elif event in {"line", "return", "exception"}:
            mapped = _frame_node_map.get(id(frame))
            if mapped is not None and mapped[0] is frame:
                node = mapped[1]
                _record_local_snapshot(node, frame, event, arg)
                if event in {"return", "exception"}:
                    _frame_node_map.pop(id(frame), None)
    finally:
        previous = _previous_trace
        if previous is not None and previous is not _trace_callback:
            try:
                previous(frame, event, arg)
            except Exception:
                pass
    return _trace_callback


def install_frame_data_capture() -> Any:
    global _previous_trace
    _frame_node_map.clear()
    _previous_trace = sys.gettrace()
    sys.settrace(_trace_callback)
    threading.settrace(_trace_callback)
    return _previous_trace


def restore_frame_data_capture(previous: Any) -> None:
    global _previous_trace
    sys.settrace(previous)
    threading.settrace(previous)
    _previous_trace = None
    _frame_node_map.clear()


def _is_complex(func: Any) -> bool:
    key = id(func)
    if key in _complex_cache:
        return _complex_cache[key]
    try:
        source = inspect.getsource(func)
        tree = ast.parse(textwrap.dedent(source))
    except Exception:
        _complex_cache[key] = False
        return False

    has_control_flow = False
    await_count = 0
    call_count = 0
    statement_count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Match)):
            has_control_flow = True
        if isinstance(node, ast.Await):
            await_count += 1
        if isinstance(node, ast.Call):
            call_count += 1
        if isinstance(node, ast.stmt):
            statement_count += 1
    result = has_control_flow or statement_count > 20 or await_count > 1 or call_count > 8
    _complex_cache[key] = result
    return result


def _callable_key(func: Any) -> str:
    return f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', getattr(func, '__name__', str(func)))}"


def _remember_func(func: Any) -> str:
    key = _callable_key(func)
    _function_registry.setdefault(key, func)
    return key


def reset_call_index() -> None:
    global _call_index_counter
    with _call_index_lock:
        _call_index_counter = 0


def next_call_index() -> int:
    global _call_index_counter
    with _call_index_lock:
        _call_index_counter += 1
        return _call_index_counter


def _make_node(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    stack = _stack_var.get()
    parent = stack[-1] if stack else None
    module_name = getattr(func, "__module__", "")
    return {
        "name": getattr(func, "__qualname__", getattr(func, "__name__", str(func))),
        "module": module_name,
        "call_index": next_call_index(),
        "parent_call_index": parent.get("call_index") if parent else None,
        "callable_key": _remember_func(func),
        "type": "normal",
        "report_excluded": _is_excluded_module(module_name),
        "input": _serialize_call(func, args, kwargs),
        "output": None,
        "duration_ms": 0,
        "children": [],
        "field_flow": [],
        "local_snapshots": [],
        "description": {},
        "error": None,
        "_complex_hint": _is_complex(func),
    }


def _enter_node(node: dict[str, Any]) -> contextvars.Token:
    roots = _roots_var.get()
    stack = _stack_var.get()
    if roots is not None:
        if stack:
            stack[-1]["children"].append(node)
        else:
            roots.append(node)
    return _stack_var.set(stack + (node,))


def _leave_node(token: contextvars.Token, node: dict[str, Any], started_at: float) -> None:
    node["duration_ms"] = round((time.perf_counter() - started_at) * 1000, 3)
    _stack_var.reset(token)


def _record_sync(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    node = _make_node(func, args, kwargs)
    token = _enter_node(node)
    profile_token = _profile_node_var.set(node)
    started_at = time.perf_counter()
    try:
        result = func(*args, **kwargs)
        node["output"] = safe_serialize(result)
        return result
    except Exception as exc:
        node["error"] = safe_serialize(exc)
        raise
    finally:
        _profile_node_var.reset(profile_token)
        _leave_node(token, node, started_at)


async def _record_async(func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    node = _make_node(func, args, kwargs)
    token = _enter_node(node)
    profile_token = _profile_node_var.set(node)
    started_at = time.perf_counter()
    try:
        result = await func(*args, **kwargs)
        node["output"] = safe_serialize(result)
        return result
    except Exception as exc:
        node["error"] = safe_serialize(exc)
        raise
    finally:
        _profile_node_var.reset(profile_token)
        _leave_node(token, node, started_at)


def _wrap_callable(func: Any) -> Any:
    if getattr(func, "__request_trace_wrapped__", False):
        return func
    if not (inspect.isfunction(func) or inspect.ismethod(func)):
        return func
    if getattr(func, "__name__", "").lower() in LOG_METHOD_NAMES:
        return func
    module_name = getattr(func, "__module__", "")
    if not _is_included_module(module_name):
        return func

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            return await _record_async(func, args, kwargs)

        wrapper = async_wrapper
    else:

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            return _record_sync(func, args, kwargs)

        wrapper = sync_wrapper

    setattr(wrapper, "__request_trace_wrapped__", True)
    setattr(wrapper, "__request_trace_original__", func)
    _wrapped_originals[id(wrapper)] = func
    return wrapper


def _patch_class(cls: type, module_name: str) -> int:
    patched = 0
    for attr_name, descriptor in list(cls.__dict__.items()):
        if attr_name.startswith("__") and attr_name.endswith("__"):
            continue
        if isinstance(descriptor, property):
            continue
        try:
            if isinstance(descriptor, staticmethod):
                original = descriptor.__func__
                wrapped = _wrap_callable(original)
                if wrapped is not original:
                    setattr(cls, attr_name, staticmethod(wrapped))
                    patched += 1
            elif isinstance(descriptor, classmethod):
                original = descriptor.__func__
                wrapped = _wrap_callable(original)
                if wrapped is not original:
                    setattr(cls, attr_name, classmethod(wrapped))
                    patched += 1
            elif inspect.isfunction(descriptor):
                wrapped = _wrap_callable(descriptor)
                if wrapped is not descriptor:
                    setattr(cls, attr_name, wrapped)
                    patched += 1
        except Exception as exc:
            _patch_warnings.append(f"{module_name}.{cls.__name__}.{attr_name}: {type(exc).__name__}: {exc}")
    return patched


def patch_module(module: ModuleType) -> int:
    module_name = getattr(module, "__name__", "")
    if not _is_included_module(module_name):
        return 0
    patched = 0
    for name, value in list(vars(module).items()):
        if name.startswith("__") and name.endswith("__"):
            continue
        try:
            if inspect.isfunction(value) and _is_included_module(getattr(value, "__module__", "")):
                wrapped = _wrap_callable(value)
                if wrapped is not value:
                    setattr(module, name, wrapped)
                    patched += 1
            elif inspect.isclass(value) and _is_included_module(getattr(value, "__module__", "")):
                patched += _patch_class(value, module_name)
        except Exception as exc:
            _patch_warnings.append(f"{module_name}.{name}: {type(exc).__name__}: {exc}")
    return patched


def import_include_modules() -> None:
    for prefix in _capture_roots or _include:
        try:
            package = importlib.import_module(prefix)
        except Exception as exc:
            _patch_warnings.append(f"import {prefix}: {type(exc).__name__}: {exc}")
            continue
        if not hasattr(package, "__path__"):
            continue
        for module_info in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
            module_name = module_info.name
            if not _is_included_module(module_name):
                continue
            try:
                importlib.import_module(module_name)
            except Exception as exc:
                _patch_warnings.append(f"import {module_name}: {type(exc).__name__}: {exc}")


def patch_loaded_modules() -> int:
    patched = 0
    for module_name, module in list(sys.modules.items()):
        if module and _is_included_module(module_name):
            patched += patch_module(module)
    return patched


def patch_fastapi_routes(app: Any) -> int:
    patched = 0
    for route in getattr(app, "routes", []):
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        module_name = getattr(endpoint, "__module__", "")
        if not _is_included_module(module_name):
            continue
        wrapped = _wrap_callable(endpoint)
        if wrapped is endpoint:
            continue
        try:
            route.endpoint = wrapped
            dependant = getattr(route, "dependant", None)
            if dependant is not None:
                dependant.call = wrapped
            patched += 1
        except Exception as exc:
            _patch_warnings.append(f"route {getattr(route, 'path', '?')}: {type(exc).__name__}: {exc}")
    return patched


def parse_curl(text: str) -> tuple[str, str, dict[str, str], Any]:
    tokens = shlex.split(text.replace("\\\n", " "))
    method = "GET"
    headers: dict[str, str] = {}
    data: str | None = None
    url = ""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.lower() == "curl":
            index += 1
            continue
        if token in ("-X", "--request") and index + 1 < len(tokens):
            method = tokens[index + 1].upper()
            index += 2
            continue
        if token in ("-H", "--header") and index + 1 < len(tokens):
            header = tokens[index + 1]
            if ":" in header:
                key, value = header.split(":", 1)
                headers[key.strip()] = value.strip()
            index += 2
            continue
        if token in ("-d", "--data", "--data-raw", "--data-binary") and index + 1 < len(tokens):
            data = tokens[index + 1]
            if method == "GET":
                method = "POST"
            index += 2
            continue
        if not token.startswith("-"):
            url = token
        index += 1
    if not url:
        raise ValueError("curl 中没有找到 URL")
    payload = json.loads(data) if data else None
    return url, method, headers, payload


def load_request(args: argparse.Namespace) -> tuple[str, str, dict[str, str], Any]:
    if args.curl_file:
        return parse_curl(Path(args.curl_file).read_text(encoding="utf-8"))
    headers = {"Content-Type": "application/json"}
    if args.json_file:
        payload = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
    elif args.json_inline:
        payload = json.loads(args.json_inline)
    else:
        payload = None
    return args.url, args.method.upper(), headers, payload


def flatten_fields(prefix: str, value: Any, out: dict[str, str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            flatten_fields(f"{prefix}.{key}" if prefix else str(key), item, out)
    elif isinstance(value, list):
        for index, item in enumerate(value[:MAX_ITEMS]):
            flatten_fields(f"{prefix}[{index}]", item, out)
    else:
        try:
            out[prefix] = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            out[prefix] = str(value)


def infer_field_flow(node: dict[str, Any]) -> None:
    parent_fields: dict[str, str] = {}
    flatten_fields(f"{node['name']}.input", node.get("input"), parent_fields)
    flatten_fields(f"{node['name']}.output", node.get("output"), parent_fields)
    for child in node.get("children", []):
        child_fields: dict[str, str] = {}
        flatten_fields(f"{child['name']}.input", child.get("input"), child_fields)
        flows = []
        for from_path, from_value in parent_fields.items():
            from_key = from_path.rsplit(".", 1)[-1]
            for to_path, to_value in child_fields.items():
                to_key = to_path.rsplit(".", 1)[-1]
                if from_key == to_key and from_value == to_value:
                    flows.append({"from": from_path, "to": to_path, "reason": "same_field_and_value"})
                elif from_value == to_value and len(from_value) > 4:
                    flows.append({"from": from_path, "to": to_path, "reason": "same_value_hash"})
                if len(flows) >= 10:
                    break
            if len(flows) >= 10:
                break
        child["field_flow"] = flows
        infer_field_flow(child)


def _iter_field_paths(value: Any, prefix: str = "", limit: int = 24) -> list[str]:
    paths: list[str] = []

    def walk(current: Any, path: str) -> None:
        if len(paths) >= limit:
            return
        if isinstance(current, dict):
            for key, item in current.items():
                child_path = f"{path}.{key}" if path else str(key)
                paths.append(child_path)
                walk(item, child_path)
                if len(paths) >= limit:
                    return
        elif isinstance(current, list):
            for index, item in enumerate(current[:5]):
                child_path = f"{path}[{index}]"
                paths.append(child_path)
                walk(item, child_path)
                if len(paths) >= limit:
                    return

    walk(value, prefix)
    return paths[:limit]


def _sample_value(value: Any, limit: int = 360) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        text = str(value)
    if len(text) > limit:
        return text[:limit] + "...（真实值已截断）"
    return text


def _field_samples(value: Any, prefix: str = "", limit: int = 10) -> list[dict[str, str]]:
    samples: list[dict[str, str]] = []

    def add(path: str, item: Any) -> None:
        if len(samples) >= limit:
            return
        samples.append({"path": path or prefix or "value", "value": _sample_value(item)})

    def walk(current: Any, path: str) -> None:
        if len(samples) >= limit:
            return
        if isinstance(current, dict):
            if not current:
                add(path or prefix or "value", {})
                return
            scalar_count = 0
            for key, item in current.items():
                child_path = f"{path}.{key}" if path else str(key)
                if isinstance(item, (dict, list)) and item:
                    walk(item, child_path)
                else:
                    add(child_path, item)
                    scalar_count += 1
                if len(samples) >= limit:
                    return
            if scalar_count == 0 and path:
                add(path, current)
        elif isinstance(current, list):
            if not current:
                add(path or prefix or "value", [])
                return
            for index, item in enumerate(current[:MAX_ITEMS]):
                child_path = f"{path}[{index}]" if path else f"[{index}]"
                if isinstance(item, (dict, list)) and item:
                    walk(item, child_path)
                else:
                    add(child_path, item)
                if len(samples) >= limit:
                    return
        else:
            add(path or prefix or "value", current)

    walk(value, prefix)
    return samples[:limit]


PLAIN_TERM_MEANINGS = {
    "recipe": "一套预先配置好的处理流程，代码会按这套流程一步步处理请求。",
    "facade": "统一入口，调用方找它拿能力，不需要知道内部怎么创建对象。",
    "session": "这次用户会话的记录本，用来把同一用户同一轮请求关联起来。",
    "snapshot": "当时那一刻冻结下来的上下文副本，后面处理时按这份副本读。",
    "provider": "具体能力提供方，代码通过它决定用哪一套实现。",
    "registry": "登记表，用来按名字查找已经注册的对象或能力。",
    "skill": "可被模型使用的一段说明或工具能力。",
    "memory": "保存下来的用户或项目相关信息，后续请求可以复用。",
    "template": "预先写好的提示词或处理模板。",
    "invocation": "一次实际调用，也就是把请求交给某个能力执行。",
    "model": "实际负责生成或处理文本的 AI 模型。",
    "traffic": "流量控制，用来决定请求能不能使用某个模型或资源。",
    "recall": "从已有记录里找回和当前请求相关的信息。",
}


def _plain_terms_for(node: dict[str, Any]) -> list[dict[str, str]]:
    text = f"{node.get('module', '')}.{node.get('name', '')}".lower()
    terms = []
    for term, meaning in PLAIN_TERM_MEANINGS.items():
        if term in text:
            terms.append({"term": term, "meaning": meaning})
    return terms[:8]


def _real_value_for_path(node: dict[str, Any], path: str) -> str:
    for section in ("input", "output"):
        prefix = f"{node.get('name')}.{section}."
        if path.startswith(prefix):
            wanted = path[len(f"{node.get('name')}.") :]
            for sample in _field_samples(node.get(section), section, 64):
                if sample["path"] == wanted:
                    return sample["value"]
    return "本次 trace 未捕获到该字段的真实值"


def _is_meaningful_sample(value: str) -> bool:
    return value not in {"null", "\"\"", "[]", "{}"} and not value.startswith("\"<")


def _is_metadata_path(path: str) -> bool:
    normalized = path.replace("[", ".[").split(".")
    if not normalized:
        return False
    return normalized[-1] in {"type", "repr", "module", "qualname", "class"}


def _first_story_sample(samples: list[dict[str, str]]) -> dict[str, str] | None:
    for sample in samples:
        if not _is_metadata_path(sample.get("path", "")) and _is_meaningful_sample(sample.get("value", "")):
            return sample
    for sample in samples:
        if not _is_metadata_path(sample.get("path", "")):
            return sample
    return samples[0] if samples else None


def _matched_transform_edges(
    real_input: list[dict[str, str]],
    real_locals: list[dict[str, str]],
    real_output: list[dict[str, str]],
    has_error: bool,
) -> list[dict[str, str]]:
    if has_error and real_input and real_output:
        input_item = _first_story_sample(real_input) or real_input[0]
        return [{
            "from": input_item["path"],
            "to": real_output[0]["path"],
            "label": "同一方法内：真实输入 → 真实异常",
        }]
    edges: list[dict[str, str]] = []
    for input_item in real_input:
        if _is_metadata_path(input_item.get("path", "")):
            continue
        input_value = input_item.get("value", "")
        if not _is_meaningful_sample(input_value):
            continue
        for local_item in real_locals:
            if _is_metadata_path(local_item.get("path", "")):
                continue
            if input_value == local_item.get("value", "") and _is_meaningful_sample(input_value):
                edges.append({
                    "from": input_item.get("path", ""),
                    "to": local_item.get("path", ""),
                    "label": "同一方法内：真实输入出现在返回前局部变量",
                })
                break
        if len(edges) >= 3:
            break
    for local_item in real_locals:
        if _is_metadata_path(local_item.get("path", "")):
            continue
        local_value = local_item.get("value", "")
        if not _is_meaningful_sample(local_value):
            continue
        for output_item in real_output:
            if _is_metadata_path(output_item.get("path", "")):
                continue
            if local_value == output_item.get("value", "") and _is_meaningful_sample(local_value):
                edges.append({
                    "from": local_item.get("path", ""),
                    "to": output_item.get("path", ""),
                    "label": "同一方法内：返回前局部变量出现在真实输出",
                })
                break
        if len(edges) >= 5:
            break
    for input_item in real_input:
        if _is_metadata_path(input_item.get("path", "")):
            continue
        input_value = input_item.get("value", "")
        if not _is_meaningful_sample(input_value):
            continue
        for output_item in real_output:
            if _is_metadata_path(output_item.get("path", "")):
                continue
            output_value = output_item.get("value", "")
            if input_value == output_value and _is_meaningful_sample(output_value):
                edges.append({
                    "from": input_item.get("path", ""),
                    "to": output_item.get("path", ""),
                    "label": "同一方法内：真实值从输入出现在输出",
                })
                break
        if len(edges) >= 5:
            break
    return edges


def _latest_local_snapshot(node: dict[str, Any]) -> dict[str, Any]:
    snapshots = node.get("local_snapshots") or []
    for snapshot in reversed(snapshots):
        if snapshot.get("locals"):
            return snapshot
    return {}


def _combined_local_values(node: dict[str, Any]) -> dict[str, Any]:
    combined: dict[str, Any] = {}
    for snapshot in node.get("local_snapshots") or []:
        for key, value in (snapshot.get("locals") or {}).items():
            combined[key] = value
    return combined


def build_data_story(node: dict[str, Any], action: str, why: str) -> dict[str, Any]:
    real_input = _field_samples(node.get("input"), "input", 10)
    combined_locals = _combined_local_values(node)
    real_locals = _field_samples(combined_locals, "locals", 60) if combined_locals else []
    real_output = _field_samples(node.get("output"), "output", 10)
    limitations: list[str] = []
    if not real_input:
        limitations.append("本次 trace 未捕获到真实输入")
    if not real_locals:
        limitations.append("本次 trace 未捕获到函数返回前局部变量快照")
    if node.get("error"):
        real_output = [{
            "path": "error",
            "value": _sample_value(node.get("error")),
        }]
    elif not real_output:
        limitations.append("本次 trace 未捕获到真实输出")

    steps: list[dict[str, Any]] = []
    diagram: list[dict[str, str]] = _matched_transform_edges(real_input, real_locals, real_output, bool(node.get("error")))
    first_input = _first_story_sample(real_input)
    first_local = _first_story_sample(real_locals)
    first_output = _first_story_sample(real_output)
    if real_input and real_output:
        if diagram:
            for edge in diagram:
                matching_input = next((item for item in real_input if item.get("path") == edge["from"]), first_input or real_input[0])
                steps.append(
                    {
                        "step": len(steps) + 1,
                        "action": "本次 trace 捕获到一个可证明的数据变化关系",
                        "from": edge["from"],
                        "to": edge["to"],
                        "real_value": matching_input["value"],
                        "why": "输入里的这个真实值在同一个方法的输出或异常中被捕获到，所以可以画成数据处理图。",
                        "evidence": "runtime_input + runtime_output",
                    }
                )
        elif real_locals:
            local_item = first_local or real_locals[0]
            from_path = (first_input or real_input[0])["path"]
            to_path = (first_output or real_output[0])["path"]
            diagram = [
                {
                    "from": from_path,
                    "to": local_item["path"],
                    "label": "同一方法内：执行过程中捕获到真实局部变量",
                },
                {
                    "from": local_item["path"],
                    "to": to_path,
                    "label": "同一方法内：局部变量快照与真实输出共同说明返回边界",
                },
            ]
            steps.append(
                {
                    "step": 1,
                    "action": "本次 trace 捕获到了这个方法返回前的真实局部变量快照",
                    "from": from_path,
                    "to": local_item["path"],
                    "real_value": local_item["value"],
                    "why": "局部变量是这个方法执行期间真实存在的数据，比只看调用链更接近方法内部实际处理。",
                    "evidence": "runtime_input + frame_locals",
                }
            )
            steps.append(
                {
                    "step": 2,
                    "action": "本次 trace 同时捕获到了这个方法的真实输出",
                    "from": local_item["path"],
                    "to": to_path,
                    "real_value": (first_output or real_output[0])["value"],
                    "why": "输出是方法交给上层的真实结果；结合局部变量快照可以看到返回前方法内部有哪些请求数据。",
                    "evidence": "frame_locals + runtime_output",
                }
            )
        else:
            steps.append(
                {
                    "step": 1,
                    "action": "本次 trace 捕获到了这个方法自己的真实输入和真实输出，但没有捕获到字段级转换关系",
                    "from": (first_input or real_input[0])["path"],
                    "to": (first_output or real_output[0])["path"],
                    "real_value": (first_input or real_input[0])["value"],
                    "why": "输入和输出都是真实数据，但无法证明哪个输入字段变成了哪个输出字段，所以不画数据处理图。",
                    "evidence": "runtime_input + runtime_output",
                }
            )
            limitations.append("本方法捕获到真实输入和输出，但没有捕获到可证明的字段级数据处理关系")
        if node.get("field_flow"):
            limitations.append("本方法存在字段传给子调用的线索，但这属于调用间传递，不放进数据处理图")
    elif not steps and real_input:
        if real_locals:
            local_item = first_local or real_locals[0]
            diagram = [{
                "from": (first_input or real_input[0])["path"],
                "to": local_item["path"],
                "label": "同一方法内：真实输入与返回前局部变量快照",
            }]
            steps.append(
                {
                    "step": 1,
                    "action": "本次 trace 捕获到真实输入和返回前局部变量",
                    "from": (first_input or real_input[0])["path"],
                    "to": local_item["path"],
                    "real_value": local_item["value"],
                    "why": "虽然没有可展示输出，但局部变量快照能说明这个方法执行期间实际握有哪些请求数据。",
                    "evidence": "runtime_input + frame_locals",
                }
            )
            limitations.append("本方法未捕获到真实输出，但已捕获返回前局部变量快照")
        else:
            steps.append(
                {
                    "step": 1,
                    "action": "本次 trace 只捕获到这个方法自己的真实输入，没有捕获到可展示的真实输出",
                    "from": (first_input or real_input[0])["path"],
                    "to": "本次 trace 未捕获到真实输出",
                    "real_value": (first_input or real_input[0])["value"],
                    "why": "没有真实输出就不能画输入到输出的数据变化图；这里不使用子调用关系冒充数据处理。",
                    "evidence": "runtime_input",
                }
            )
            limitations.append("本方法未捕获到真实输出，数据处理图不展示调用关系")
    elif not steps and real_output:
        steps.append(
            {
                "step": 1,
                "action": "本次 trace 只捕获到这个方法自己的真实输出，没有捕获到可展示的真实输入",
                "from": "本次 trace 未捕获到真实输入",
                "to": (first_output or real_output[0])["path"],
                "real_value": (first_output or real_output[0])["value"],
                "why": "没有真实输入就不能画输入到输出的数据变化图；这里不使用子调用关系冒充数据处理。",
                "evidence": "runtime_output",
            }
        )
        limitations.append("本方法未捕获到真实输入，数据处理图不展示调用关系")
    else:
        steps.append(
            {
                "step": 1,
                "action": "本次 trace 没捕获到这个方法自己的真实输入/输出，只能确认这个方法被执行了",
                "from": "本次 trace 未捕获到真实输入",
                "to": "本次 trace 未捕获到真实输出",
                "real_value": "本次 trace 未捕获到可展示的真实值",
                "why": "没有同一方法内的真实数据证据时不能模拟、编造或用调用关系替代数据处理。",
                "evidence": "call_index",
            }
        )
        limitations.append("本次 trace 没捕获到足够的同方法数据处理关系")

    plain_summary = f"这个方法在本次请求里主要做一件事：{action}"
    if first_input:
        plain_summary += f" 它先拿到 `{first_input['path']}` 这个真实数据。"
    if first_local:
        plain_summary += f" 执行返回前，trace 还抓到了 `{first_local['path']}` 这个真实局部变量。"
    if node.get("error"):
        plain_summary += " 本次执行最后记录到了真实异常。"
    elif first_output:
        plain_summary += f" 最后交出 `{first_output['path']}`。"

    return {
        "plain_summary": plain_summary,
        "real_input": real_input,
        "real_locals": real_locals,
        "local_snapshot_count": len(node.get("local_snapshots") or []),
        "transform_steps": steps,
        "diagram": diagram,
        "real_output": real_output,
        "plain_terms": _plain_terms_for(node),
        "limitations": list(dict.fromkeys(limitations)),
    }


def _first_sentence(text: str | None, limit: int = 160) -> str:
    if not text:
        return ""
    cleaned = " ".join(text.strip().split())
    for delimiter in ("。", ".", "\n"):
        if delimiter in cleaned:
            cleaned = cleaned.split(delimiter, 1)[0]
            break
    return cleaned[:limit]


def _ast_text(node: ast.AST, limit: int = 160) -> str:
    try:
        text = ast.unparse(node)
    except Exception:
        text = type(node).__name__
    text = " ".join(text.split())
    return text[:limit] + ("..." if len(text) > limit else "")


def _names_in_ast(node: ast.AST) -> list[str]:
    names: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id not in names:
            names.append(child.id)
        elif isinstance(child, ast.arg) and child.arg not in names:
            names.append(child.arg)
        elif isinstance(child, ast.Attribute) and child.attr not in names:
            names.append(child.attr)
    return names[:16]


def _target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [target.attr]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for item in target.elts:
            names.extend(_target_names(item))
        return names
    return []


def _step_meaning_from_statement(stmt: ast.stmt) -> str:
    if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        return "这一步把计算出来的数据放进变量，后面的代码会继续用它。"
    if isinstance(stmt, ast.Return):
        return "这一步决定这个方法最终交给上层的结果。"
    if isinstance(stmt, ast.If):
        return "这一步根据当前数据选择不同处理路径。"
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
        return "这一步会重复处理一组数据或持续等待某个条件。"
    if isinstance(stmt, ast.Try):
        return "这一步把可能失败的处理包起来，失败时会走异常处理逻辑。"
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return "这一步在一个受控上下文中处理数据，通常用于资源、连接或运行时环境管理。"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        return "这一步执行一个动作；如果它没有直接返回给上层，影响通常体现在局部变量、副作用或后续调用里。"
    return "这一步是源码中的一个处理步骤，需要结合本次运行数据理解它的作用。"


def _extract_source_logic_steps(func: Any) -> list[dict[str, Any]]:
    try:
        source = textwrap.dedent(inspect.getsource(func))
        tree = ast.parse(source)
    except Exception:
        return []
    function_node = next(
        (item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))),
        None,
    )
    if function_node is None:
        return []
    steps: list[dict[str, Any]] = []
    for stmt in function_node.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            continue
        writes: list[str] = []
        reads: list[str] = []
        kind = type(stmt).__name__
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                writes.extend(_target_names(target))
            reads = _names_in_ast(stmt.value)
            kind = "assign"
        elif isinstance(stmt, ast.AnnAssign):
            writes = _target_names(stmt.target)
            reads = _names_in_ast(stmt.value) if stmt.value else []
            kind = "assign"
        elif isinstance(stmt, ast.AugAssign):
            writes = _target_names(stmt.target)
            reads = _names_in_ast(stmt.value) + _target_names(stmt.target)
            kind = "assign"
        elif isinstance(stmt, ast.Return):
            reads = _names_in_ast(stmt.value) if stmt.value else []
            kind = "return"
        elif isinstance(stmt, ast.If):
            reads = _names_in_ast(stmt.test)
            kind = "branch"
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            writes = _target_names(stmt.target)
            reads = _names_in_ast(stmt.iter)
            kind = "loop"
        elif isinstance(stmt, ast.While):
            reads = _names_in_ast(stmt.test)
            kind = "loop"
        elif isinstance(stmt, ast.Try):
            reads = _names_in_ast(stmt)
            kind = "try"
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            reads = _names_in_ast(stmt)
            kind = "context"
        elif isinstance(stmt, ast.Expr):
            reads = _names_in_ast(stmt)
            kind = "call" if isinstance(stmt.value, ast.Call) else "expr"
        steps.append(
            {
                "step": len(steps) + 1,
                "kind": kind,
                "source": _ast_text(stmt),
                "reads": list(dict.fromkeys(reads))[:10],
                "writes": list(dict.fromkeys(writes))[:10],
                "meaning": _step_meaning_from_statement(stmt),
            }
        )
        if len(steps) >= 12:
            break
    return steps


def _samples_for_logic(node: dict[str, Any]) -> list[dict[str, str]]:
    story = node.get("data_story") or {}
    samples: list[dict[str, str]] = []
    samples.extend(story.get("real_input") or [])
    samples.extend(story.get("real_locals") or [])
    samples.extend(story.get("real_output") or [])
    if node.get("error"):
        samples.extend(_field_samples(node.get("error"), "error", 8))
    return samples


def _runtime_evidence_for_names(names: list[str], samples: list[dict[str, str]]) -> list[dict[str, str]]:
    evidence: list[dict[str, str]] = []
    lowered_names = [name.lower() for name in names if name and name not in {"self", "cls"}]
    for sample in samples:
        path = str(sample.get("path", ""))
        path_lower = path.lower()
        if any(name == path_lower.split(".")[-1] or name in path_lower for name in lowered_names):
            evidence.append({"path": path, "value": str(sample.get("value", ""))})
        if len(evidence) >= 5:
            break
    return evidence


def build_logic_story(node: dict[str, Any], func: Any) -> dict[str, Any]:
    code_steps = _extract_source_logic_steps(func) if func is not None else []
    samples = _samples_for_logic(node)
    runtime_steps: list[dict[str, Any]] = []
    for step in code_steps:
        names = list(dict.fromkeys((step.get("reads") or []) + (step.get("writes") or [])))
        evidence = _runtime_evidence_for_names(names, samples)
        runtime_steps.append(
            {
                "step": step["step"],
                "code_logic": step["meaning"],
                "source": step["source"],
                "runtime_evidence": evidence,
                "plain_explanation": _plain_logic_explanation(step, evidence),
            }
        )
    if not runtime_steps:
        runtime_steps.append(
            {
                "step": 1,
                "code_logic": "本次 trace 没拿到这个方法的源码步骤，只能结合运行时数据解释。",
                "source": "源码不可用",
                "runtime_evidence": samples[:5],
                "plain_explanation": "源码不可用时，报告只展示本次真实输入、返回前局部变量和输出，不编造代码逻辑。",
            }
        )
    return {
        "plain_summary": _combined_logic_summary(node, runtime_steps),
        "code_runtime_steps": runtime_steps,
        "data_points_used": samples[:12],
    }


def _plain_logic_explanation(step: dict[str, Any], evidence: list[dict[str, str]]) -> str:
    if evidence:
        evidence_text = "；".join(f"{item['path']}={item['value']}" for item in evidence[:3])
        return f"代码这一步的作用是：{step['meaning']} 本次运行时能看到的真实数据是：{evidence_text}。"
    return f"代码这一步的作用是：{step['meaning']} 本次 trace 没在 input/locals/output 里找到同名字段，但源码步骤仍然真实存在。"


def _combined_logic_summary(node: dict[str, Any], runtime_steps: list[dict[str, Any]]) -> str:
    data_story = node.get("data_story") or {}
    input_count = len(data_story.get("real_input") or [])
    local_count = len(data_story.get("real_locals") or [])
    output_count = len(data_story.get("real_output") or [])
    return (
        f"这个方法的解释按源码顺序展开：先看代码每一步想做什么，再把本次请求捕获到的 "
        f"{input_count} 个输入字段、{local_count} 个返回前局部变量、{output_count} 个输出字段填进去。"
    )


def _source_features(func: Any) -> dict[str, Any]:
    features: dict[str, Any] = {
        "doc": _first_sentence(inspect.getdoc(func)),
        "has_branch": False,
        "has_loop": False,
        "has_try": False,
        "await_count": 0,
        "constructs": [],
        "calls": [],
        "returns_value": False,
    }
    try:
        source = inspect.getsource(func)
        tree = ast.parse(textwrap.dedent(source))
    except Exception:
        return features

    constructs: list[str] = []
    calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.Match)):
            features["has_branch"] = True
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            features["has_loop"] = True
        elif isinstance(node, ast.Try):
            features["has_try"] = True
        elif isinstance(node, ast.Await):
            features["await_count"] += 1
        elif isinstance(node, ast.Return) and node.value is not None:
            features["returns_value"] = True
        elif isinstance(node, ast.Call):
            call_name = _ast_call_name(node.func)
            if call_name:
                calls.append(call_name)
                if call_name[:1].isupper():
                    constructs.append(call_name)

    features["constructs"] = list(dict.fromkeys(constructs))[:8]
    features["calls"] = list(dict.fromkeys(calls))[:12]
    return features


def _ast_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _ast_call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _verb_explanation(name: str) -> tuple[str, str]:
    lowered = name.lower()
    if any(word in lowered for word in ("build", "make", "create", "compose")):
        return "构造本次请求后续步骤需要的数据对象或上下文。", "把零散输入整理成下游接口能稳定消费的结构。"
    if any(word in lowered for word in ("get", "resolve", "load", "require")):
        return "解析或取得后续处理依赖的数据、服务或配置。", "避免调用方直接了解依赖的创建和查找细节。"
    if any(word in lowered for word in ("validate", "parse", "unwrap", "normalize", "extract")):
        return "校验、解析或规范化输入数据。", "减少下游逻辑面对多种输入格式和异常值的复杂度。"
    if any(word in lowered for word in ("run", "execute", "invoke", "handle")):
        return "执行当前业务阶段的核心流程。", "把入口请求推进到实际业务处理或编排逻辑。"
    if any(word in lowered for word in ("save", "write", "store", "record", "append")):
        return "保存或记录处理结果。", "让本次请求产生的状态、日志或业务结果可以被后续流程复用。"
    if any(word in lowered for word in ("close", "shutdown", "cleanup")):
        return "释放本次流程中创建或持有的资源。", "避免连接、会话或运行时对象泄露。"
    return "处理本次调用链中的一个业务或辅助步骤。", "将父方法的一部分职责拆分到当前方法中执行。"


def _purpose_for_child(parent: dict[str, Any], child: dict[str, Any]) -> str:
    child_name = child.get("name", "")
    child_module = child.get("module", "")
    action, why = _verb_explanation(child_name)
    if child.get("field_flow"):
        first_flow = child["field_flow"][0]
        return f"{action} 本次调用还承接字段流 {first_flow['from']} -> {first_flow['to']}。"
    if "service" in child_name.lower() or "service" in child_module.lower():
        return "取得或调用服务对象，让父方法继续执行业务流程。"
    if "trace" in child_name.lower():
        return "建立或维护请求追踪上下文，便于日志和错误响应关联到当前请求。"
    if child.get("type") == "leaf":
        return f"{action} {why}"
    return action


def _side_effects_for(node: dict[str, Any], features: dict[str, Any]) -> list[str]:
    text = f"{node.get('module', '')}.{node.get('name', '')} {' '.join(features.get('calls', []))}".lower()
    effects: list[str] = []
    if any(word in text for word in ("log", "logger")):
        effects.append("记录日志")
    if any(word in text for word in ("save", "write", "store", "append", "persist", "memory", "session")):
        effects.append("可能写入或更新运行时状态、会话、记忆或文件/数据库")
    if any(word in text for word in ("http", "request", "client", "redis", "mysql", "database", "db")):
        effects.append("可能访问外部服务、缓存或数据库")
    if any(word in text for word in ("close", "shutdown")):
        effects.append("释放资源或关闭运行时对象")
    return list(dict.fromkeys(effects))


def describe_node(node: dict[str, Any]) -> None:
    for child in node.get("children", []):
        describe_node(child)

    func = _function_registry.get(node.get("callable_key", ""))
    features = _source_features(func) if func is not None else {}
    action, why = _verb_explanation(node.get("name", ""))
    input_fields = _iter_field_paths(node.get("input"), "input")
    output_fields = _iter_field_paths(node.get("output"), "output")
    evidence: list[str] = [
        f"函数名：{node.get('name', '')}",
        f"模块：{node.get('module', '')}",
        f"真实子调用数量：{len(node.get('children', []))}",
    ]
    if features.get("doc"):
        evidence.append(f"docstring：{features['doc']}")
    ast_notes: list[str] = []
    if features.get("has_branch"):
        ast_notes.append("包含分支判断")
    if features.get("has_loop"):
        ast_notes.append("包含循环")
    if features.get("has_try"):
        ast_notes.append("包含异常处理")
    if features.get("await_count"):
        ast_notes.append(f"包含 {features['await_count']} 个 await")
    if features.get("constructs"):
        ast_notes.append("构造对象：" + ", ".join(features["constructs"][:5]))
    if ast_notes:
        evidence.append("源码 AST：" + "；".join(ast_notes))
    if node.get("field_flow"):
        evidence.append("字段流：" + "; ".join(f"{flow['from']} -> {flow['to']}" for flow in node["field_flow"][:3]))
    if node.get("error"):
        evidence.append("本次节点记录到异常")

    data_handling = [action]
    if input_fields:
        data_handling.append("读取或接收字段：" + ", ".join(input_fields[:8]))
    if output_fields:
        data_handling.append("产出字段：" + ", ".join(output_fields[:8]))
    if features.get("constructs"):
        data_handling.append("构造对象：" + ", ".join(features["constructs"][:5]))
    if node.get("field_flow"):
        data_handling.append(
            "把字段传递给子调用：" + "; ".join(
                f"{flow['from']} -> {flow['to']}" for flow in node["field_flow"][:3]
            )
        )
    if node.get("error"):
        data_handling.append("本次执行产生异常，异常信息已记录在 error 字段；是否转换为响应取决于上层调用。")

    child_call_purposes = [
        {
            "child": f"{child.get('module', '')}.{child.get('name', '')}",
            "purpose": _purpose_for_child(node, child),
        }
        for child in node.get("children", [])[:12]
    ]

    summary_parts = []
    if features.get("doc"):
        summary_parts.append(features["doc"])
    summary_parts.append(action)
    summary = "；".join(part for part in summary_parts if part)
    if node.get("type") == "entry":
        summary = "入口方法。" + summary
    elif node.get("type") == "leaf":
        summary = "叶子方法。" + summary
    elif node.get("type") == "complex":
        summary = "复杂方法。" + summary

    confidence = "high" if features.get("doc") or node.get("children") or input_fields or output_fields else "low"
    if func is None:
        confidence = "low"
        evidence.append("未能定位原始函数对象，说明仅基于运行时节点信息生成")

    node["description"] = {
        "summary": summary or "无法从本次 trace 判断该方法的具体业务作用。",
        "data_handling": data_handling,
        "why": [why],
        "input_fields": input_fields,
        "output_fields": output_fields,
        "child_call_purposes": child_call_purposes,
        "side_effects": _side_effects_for(node, features),
        "evidence": evidence,
        "confidence": confidence,
    }
    node["data_story"] = build_data_story(node, action, why)
    node["logic_story"] = build_logic_story(node, func)


def finalize_node_types(nodes: list[dict[str, Any]], is_root: bool = True) -> None:
    for node in nodes:
        finalize_node_types(node.get("children", []), False)
        if is_root:
            node["type"] = "entry"
        elif node.pop("_complex_hint", False):
            node["type"] = "complex"
        elif not node.get("children"):
            node["type"] = "leaf"
        else:
            node["type"] = "normal"


def enrich_descriptions(nodes: list[dict[str, Any]]) -> None:
    for node in nodes:
        describe_node(node)


def write_json(out_dir: Path, payload: dict[str, Any]) -> None:
    (out_dir / "request_trace.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def node_title(node: dict[str, Any]) -> str:
    marker = {"entry": "入口方法", "complex": "复杂方法 🔵", "leaf": "叶子方法 🔴"}.get(
        node.get("type"), "普通方法"
    )
    return f"{node['module']}.{node['name']}（{marker}，{node['duration_ms']}ms）"


def node_anchor(node: dict[str, Any], path: str | None = None) -> str:
    call_index = node.get("call_index")
    if call_index is not None:
        return f"node-{call_index}"
    if path:
        return f"node-{path}"
    fallback = f"{node.get('module', '')}.{node.get('name', '')}"
    return "node-" + str(abs(hash(fallback)))


def render_md_node(node: dict[str, Any], depth: int = 0) -> list[str]:
    indent = "  " * depth
    marker = ""
    description = node.get("description") or {}
    data_story = node.get("data_story") or {}
    logic_story = node.get("logic_story") or {}
    if node["type"] == "leaf":
        marker = " <span style=\"color:red\">（叶子方法 🔴）</span>"
    elif node["type"] == "complex":
        marker = " <span style=\"color:blue\">（复杂方法 🔵）</span>"
    elif node["type"] == "entry":
        marker = "（入口方法）"
    lines = [
        f"{indent}方法：#{node.get('call_index')} `{node['module']}.{node['name']}`{marker}",
        f"{indent}简介：{node['type']}，耗时 {node['duration_ms']} ms，parent #{node.get('parent_call_index') or 'root'}",
        f"{indent}一句话：{data_story.get('plain_summary') or description.get('summary', '无法从本次 trace 判断。')}",
    ]
    if logic_story:
        lines.append(f"{indent}代码逻辑 + 本次运行数据：")
        lines.append(f"{indent}- {logic_story.get('plain_summary', '无法从本次 trace 判断。')}")
        for step in logic_story.get("code_runtime_steps", [])[:10]:
            lines.append(f"{indent}- 第 {step.get('step')} 步：{step.get('plain_explanation')}")
            lines.append(f"{indent}  源码：`{step.get('source')}`")
            evidence = step.get("runtime_evidence") or []
            if evidence:
                lines.append(f"{indent}  本次真实数据：")
                for item in evidence[:4]:
                    lines.append(f"{indent}  - `{item.get('path')}` = `{item.get('value')}`")
            else:
                lines.append(f"{indent}  本次真实数据：没有找到同名 input/locals/output 字段")
    lines.append(f"{indent}它拿到的真实数据：")
    if data_story.get("real_input"):
        for item in data_story["real_input"]:
            lines.append(f"{indent}- `{item.get('path')}` = `{item.get('value')}`")
    else:
        lines.append(f"{indent}- 本次 trace 未捕获到真实输入")
    lines.append(f"{indent}返回前局部变量快照：")
    if data_story.get("real_locals"):
        for item in data_story["real_locals"]:
            lines.append(f"{indent}- `{item.get('path')}` = `{item.get('value')}`")
    else:
        lines.append(f"{indent}- 本次 trace 未捕获到返回前局部变量")
    if data_story.get("diagram"):
        lines.append(f"{indent}数据处理图：")
        for edge in data_story["diagram"]:
            lines.append(f"{indent}- `{edge.get('from')}` --{edge.get('label')}--> `{edge.get('to')}`")
    else:
        lines.append(f"{indent}数据处理图：本次 trace 没捕获到足够的数据处理关系")
    if data_story.get("transform_steps"):
        lines.append(f"{indent}一步一步怎么处理：")
        for step in data_story["transform_steps"]:
            lines.append(
                f"{indent}- 第 {step.get('step')} 步：{step.get('action')}；"
                f"`{step.get('from')}` -> `{step.get('to')}`；真实值：`{step.get('real_value')}`；"
                f"为什么：{step.get('why')}；依据：`{step.get('evidence')}`"
            )
    lines.append(f"{indent}它交出的真实结果：")
    if data_story.get("real_output"):
        for item in data_story["real_output"]:
            lines.append(f"{indent}- `{item.get('path')}` = `{item.get('value')}`")
    else:
        lines.append(f"{indent}- 本次 trace 未捕获到真实输出")
    if data_story.get("plain_terms"):
        lines.append(f"{indent}内部词解释：")
        for item in data_story["plain_terms"]:
            lines.append(f"{indent}- `{item.get('term')}`：{item.get('meaning')}")
    if data_story.get("limitations"):
        lines.append(f"{indent}数据限制：")
        for item in data_story["limitations"]:
            lines.append(f"{indent}- {item}")
    lines.append(f"{indent}原始摘要：{description.get('summary', '无法从本次 trace 判断。')}")
    if description.get("data_handling"):
        lines.append(f"{indent}数据处理：")
        for item in description["data_handling"]:
            lines.append(f"{indent}- {item}")
    if description.get("why"):
        lines.append(f"{indent}为什么：")
        for item in description["why"]:
            lines.append(f"{indent}- {item}")
    if description.get("child_call_purposes"):
        lines.append(f"{indent}子调用目的：")
        for item in description["child_call_purposes"]:
            lines.append(f"{indent}- `{item['child']}`：{item['purpose']}")
    if description.get("side_effects"):
        lines.append(f"{indent}副作用：")
        for item in description["side_effects"]:
            lines.append(f"{indent}- {item}")
    if description.get("evidence"):
        lines.append(f"{indent}依据：`{'; '.join(description['evidence'][:6])}`")
    lines.append(f"{indent}入参：`{json.dumps(node.get('input'), ensure_ascii=False)}`")
    lines.append(f"{indent}出参：`{json.dumps(node.get('output'), ensure_ascii=False)}`")
    if node.get("error"):
        lines.append(f"{indent}异常：`{json.dumps(node['error'], ensure_ascii=False)}`")
    if node["type"] == "complex":
        lines.extend(
            [
                f"{indent}<span style=\"color:blue\">逻辑说明 🔵：</span>",
                f"{indent}- 该方法源码包含分支、循环、异常处理、多次 await/调用，或语句数量较多。",
            ]
        )
    lines.append("")
    for child in node.get("children", []):
        lines.extend(render_md_node(child, depth + 1))
    return lines


def write_markdown(out_dir: Path, report: dict[str, Any]) -> None:
    data_capture = report.get("data_capture_summary") or {}
    capture_roots = report.get("capture_roots") or report.get("include") or []
    hide_prefixes = display_hide_prefixes(report)
    display_tree = visible_report_tree(report["tree"], hide_prefixes)
    display_timeline = visible_timeline(report)
    hidden_count = len(report.get("timeline", [])) - len(display_timeline)
    lines = [
        "# Request Trace",
        "",
        "说明：本报告基于单次运行时捕获生成。方法说明和字段流均为基于运行时与源码的推断结果，不保证 100% 精确。",
        "",
        f"- 请求：`{report['request']['method']} {report['request']['url']}`",
        f"- include：`{', '.join(report['include'])}`",
        f"- capture roots：`{', '.join(capture_roots)}`",
        f"- data capture：`{report.get('data_capture_mode', 'boundary_only')}`",
        f"- exclude：已配置 `{len(report['exclude'])}` 个 report-only 展示规则",
        f"- exclude 语义：`{report.get('exclude_semantics', 'report_only')}`（只影响报告展示提示，不影响真实数据捕获）",
        f"- 报告展示已隐藏 exclude 命中节点：`{hidden_count}` 个；完整捕获链路仍保留在 `request_trace.json`",
        f"- HTTP 状态：`{report['response']['status_code']}`",
        f"- 捕获到返回前局部变量的方法数：`{data_capture.get('nodes_with_frame_locals', 0)}`",
        "",
    ]
    if data_capture.get("should_warn_user"):
        lines.extend(
            [
                f"**<span style=\"color:red\">数据捕获不完整：{data_capture.get('nodes_without_data_diagram')} / {data_capture.get('total_nodes')} 个方法没有生成可证明的真实数据处理图。</span>**",
                "",
                "为什么会这样：",
            ]
        )
        for item in data_capture.get("why", []):
            lines.append(f"- {sanitize_display_text(str(item), hide_prefixes)}")
        lines.extend(["", "用户应该怎么调整："])
        for item in data_capture.get("how_to_get_more_data", []):
            lines.append(f"- {sanitize_display_text(str(item), hide_prefixes)}")
        lines.append("")
    lines.extend(["## 按调用顺序", ""])
    for item in display_timeline:
        parent = item.get("parent_call_index")
        parent_text = f"parent #{parent}" if parent is not None else "root"
        lines.append(
            f"- #{item.get('call_index')} {item.get('module')}.{item.get('name')} "
            f"({item.get('type')}, {item.get('duration_ms')} ms, {parent_text})"
        )
    lines.extend(
        [
            "",
            "## 调用树",
            "",
        ]
    )
    for node in display_tree:
        lines.extend(render_md_node(node))
    if report.get("patch_warnings"):
        lines.extend(["## Patch Warnings", ""])
        for warning in report["patch_warnings"]:
            lines.append(f"- `{warning}`")
    (out_dir / "request_trace.md").write_text("\n".join(lines), encoding="utf-8")


def _html_list(items: list[Any]) -> str:
    if not items:
        return "<p class=\"empty\">无</p>"
    rendered = []
    for item in items:
        if isinstance(item, dict) and "child" in item:
            rendered.append(
                f"<li><code>{html.escape(str(item.get('child', '')))}</code>："
                f"{html.escape(str(item.get('purpose', '')))}</li>"
            )
        else:
            rendered.append(f"<li>{html.escape(str(item))}</li>")
    return "<ul>" + "\n".join(rendered) + "</ul>"


def _html_samples(items: list[dict[str, Any]], empty_text: str) -> str:
    if not items:
        return f"<p class=\"empty\">{html.escape(empty_text)}</p>"
    rows = []
    for item in items:
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('path', '')))}</code></td>"
            f"<td><pre>{html.escape(str(item.get('value', '')))}</pre></td>"
            "</tr>"
        )
    return "<table class=\"data-table\"><tbody>" + "\n".join(rows) + "</tbody></table>"


def _html_steps(items: list[dict[str, Any]]) -> str:
    if not items:
        return "<p class=\"empty\">本次 trace 没捕获到足够的数据处理步骤</p>"
    rendered = []
    for item in items:
        rendered.append(
            "<li>"
            f"<strong>第 {html.escape(str(item.get('step', '')))} 步：</strong>"
            f"{html.escape(str(item.get('action', '')))}"
            "<div class=\"step-flow\">"
            f"<code>{html.escape(str(item.get('from', '')))}</code>"
            "<span>→</span>"
            f"<code>{html.escape(str(item.get('to', '')))}</code>"
            "</div>"
            f"<p><strong>真实值：</strong><code>{html.escape(str(item.get('real_value', '')))}</code></p>"
            f"<p><strong>为什么：</strong>{html.escape(str(item.get('why', '')))}</p>"
            f"<p><strong>依据：</strong><code>{html.escape(str(item.get('evidence', '')))}</code></p>"
            "</li>"
        )
    return "<ol class=\"steps\">" + "\n".join(rendered) + "</ol>"


def _html_logic_story(story: dict[str, Any]) -> str:
    if not story:
        return "<p class=\"empty\">本次 trace 未生成代码逻辑解释</p>"
    rendered = []
    for step in story.get("code_runtime_steps", [])[:10]:
        evidence = step.get("runtime_evidence") or []
        evidence_html = _html_samples(evidence, "没有找到同名 input/locals/output 字段")
        rendered.append(
            "<li>"
            f"<p><strong>第 {html.escape(str(step.get('step', '')))} 步：</strong>{html.escape(str(step.get('plain_explanation', '')))}</p>"
            f"<p><strong>源码：</strong><code>{html.escape(str(step.get('source', '')))}</code></p>"
            f"<div><strong>本次真实数据：</strong>{evidence_html}</div>"
            "</li>"
        )
    return (
        f"<p class=\"plain-summary\">{html.escape(str(story.get('plain_summary', '')))}</p>"
        + "<ol class=\"steps logic-steps\">"
        + "\n".join(rendered)
        + "</ol>"
    )


def _html_diagram(items: list[dict[str, Any]]) -> str:
    if not items:
        return "<p class=\"empty\">本方法没有捕获到同一方法内的真实输入到真实输出变化；这里不使用调用关系冒充数据处理图</p>"
    lines = []
    for item in items:
        lines.append(
            f"{item.get('from', '')}\n  ↓ {item.get('label', '')}\n{item.get('to', '')}"
        )
    return "<pre class=\"data-diagram\">" + html.escape("\n\n".join(lines)) + "</pre>"


def render_data_story_html(node: dict[str, Any]) -> str:
    story = node.get("data_story") or {}
    logic_story = node.get("logic_story") or {}
    terms = story.get("plain_terms") or []
    limitations = story.get("limitations") or []
    return f"""
  <section class="data-story">
    <h3>这个方法到底在干嘛</h3>
    <p class="plain-summary">{html.escape(str(story.get('plain_summary') or '无法从本次 trace 判断。'))}</p>
    <div>
      <h4>代码逻辑 + 本次运行数据</h4>
      {_html_logic_story(logic_story)}
    </div>
    <div class="story-grid">
      <div>
        <h4>它拿到的真实数据</h4>
        {_html_samples(story.get('real_input') or [], '本次 trace 未捕获到真实输入')}
      </div>
      <div>
        <h4>它交出的真实结果</h4>
        {_html_samples(story.get('real_output') or [], '本次 trace 未捕获到真实输出')}
      </div>
    </div>
    <div>
      <h4>返回前局部变量快照</h4>
      {_html_samples(story.get('real_locals') or [], '本次 trace 未捕获到返回前局部变量')}
    </div>
    <div>
      <h4>数据处理图</h4>
      {_html_diagram(story.get('diagram') or [])}
    </div>
    <div>
      <h4>一步一步怎么处理</h4>
      {_html_steps(story.get('transform_steps') or [])}
    </div>
    <div class="story-grid">
      <div>
        <h4>内部词解释</h4>
        {_html_list([f"{item.get('term')}：{item.get('meaning')}" for item in terms])}
      </div>
      <div>
        <h4>数据限制</h4>
        {_html_list(limitations)}
      </div>
    </div>
  </section>
"""


def render_description_html(node: dict[str, Any]) -> str:
    description = node.get("description") or {}
    return f"""
  <section class="desc">
    <div class="desc-grid">
      <div>
        <h4>作用</h4>
        <p>{html.escape(str(description.get('summary', '无法从本次 trace 判断。')))}</p>
      </div>
      <div>
        <h4>为什么</h4>
        {_html_list(description.get('why') or [])}
      </div>
      <div>
        <h4>数据处理</h4>
        {_html_list(description.get('data_handling') or [])}
      </div>
      <div>
        <h4>子调用目的</h4>
        {_html_list(description.get('child_call_purposes') or [])}
      </div>
      <div>
        <h4>副作用</h4>
        {_html_list(description.get('side_effects') or [])}
      </div>
      <div>
        <h4>依据</h4>
        {_html_list(description.get('evidence') or [])}
        <p class="confidence">confidence: {html.escape(str(description.get('confidence', 'unknown')))}</p>
      </div>
    </div>
  </section>
"""


def render_html_node(node: dict[str, Any]) -> str:
    color = {
        "entry": "#137333",
        "complex": "#1558d6",
        "leaf": "#b3261e",
        "normal": "#202124",
    }.get(node.get("type"), "#202124")
    body_payload = {k: v for k, v in node.items() if k not in ("children", "description")}
    body = html.escape(json.dumps(body_payload, ensure_ascii=False, indent=2))
    data_story = render_data_story_html(node)
    description = render_description_html(node)
    anchor = node_anchor(node)
    report_excluded = bool(node.get("report_excluded"))
    classes = "node-detail report-excluded" if report_excluded else "node-detail"
    badge = '<span class="exclude-badge">报告展示 exclude 命中</span>' if report_excluded else ""
    return f"""
<article id="{anchor}" class="{classes}" data-search="{html.escape(str(node.get('module', '')))} {html.escape(str(node.get('name', '')))} {html.escape(str((node.get('description') or {}).get('summary', '')))}">
  <header class="node-detail-head">
    <a href="#{anchor}" style="color:{color}">{html.escape(node_title(node))}</a>{badge}
    <span class="node-parent">parent #{html.escape(str(node.get('parent_call_index') or 'root'))}</span>
  </header>
  {data_story}
  {description}
  <details class="raw-node">
    <summary>原始节点数据</summary>
    <pre>{body}</pre>
  </details>
</article>
"""


def render_nav_node(node: dict[str, Any], path: str = "0") -> str:
    children = "\n".join(
        render_nav_node(child, f"{path}-{index}")
        for index, child in enumerate(node.get("children", []), start=1)
    )
    child_html = f"<ol>{children}</ol>" if children else ""
    nav_classes = f"trace-nav-link {node.get('type', 'normal')}"
    if node.get("report_excluded"):
        nav_classes += " report-excluded"
    return (
        f"<li data-call-index=\"{html.escape(str(node.get('call_index', '')))}\" "
        f"data-report-excluded=\"{str(bool(node.get('report_excluded'))).lower()}\" "
        f"data-search=\"{html.escape(str(node.get('module', '')))} {html.escape(str(node.get('name', '')))} {html.escape(str((node.get('description') or {}).get('summary', '')))}\">"
        f"<a class=\"{html.escape(nav_classes)}\" "
        f"href=\"#{html.escape(node_anchor(node, path))}\">"
        f"{html.escape(node.get('name', 'unknown'))}"
        "</a>"
        f"{child_html}"
        "</li>"
    )


def render_nav(nodes: list[dict[str, Any]]) -> str:
    return (
        "<ol class=\"trace-nav-tree\">"
        + "\n".join(render_nav_node(node, str(index)) for index, node in enumerate(nodes, start=1))
        + "</ol>"
    )


def flatten_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for node in nodes:
        flat.append(node)
        flat.extend(flatten_nodes(node.get("children", [])))
    return flat


def display_hide_prefixes(report: dict[str, Any]) -> tuple[str, ...]:
    return tuple(prefix for prefix in report.get("exclude", []) if str(prefix).startswith("src."))


def sanitize_display_text(text: str, prefixes: tuple[str, ...]) -> str:
    result = text
    for prefix in prefixes:
        result = result.replace(prefix, "[已按 exclude 隐藏]")
    return result


def sanitize_display_value(value: Any, prefixes: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return sanitize_display_text(value, prefixes)
    if isinstance(value, dict):
        return {
            sanitize_display_text(str(key), prefixes): sanitize_display_value(item, prefixes)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_display_value(item, prefixes) for item in value]
    return value


def visible_report_tree(nodes: list[dict[str, Any]], prefixes: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    visible: list[dict[str, Any]] = []
    for node in nodes:
        children = visible_report_tree(node.get("children", []), prefixes)
        if node.get("report_excluded"):
            visible.extend(children)
            continue
        display_node = {
            key: sanitize_display_value(value, prefixes)
            for key, value in node.items()
            if key != "children"
        }
        display_node["children"] = children
        visible.append(display_node)
    return visible


def visible_timeline(report: dict[str, Any]) -> list[dict[str, Any]]:
    prefixes = display_hide_prefixes(report)
    return [
        sanitize_display_value(item, prefixes)
        for item in report.get("timeline", [])
        if not item.get("report_excluded")
    ]


def build_timeline(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(flatten_nodes(nodes), key=lambda node: node.get("call_index") or 0)
    return [
        {
            "call_index": node.get("call_index"),
            "parent_call_index": node.get("parent_call_index"),
            "module": node.get("module"),
            "name": node.get("name"),
            "type": node.get("type"),
            "duration_ms": node.get("duration_ms"),
            "summary": (node.get("description") or {}).get("summary"),
            "has_error": bool(node.get("error")),
            "report_excluded": bool(node.get("report_excluded")),
        }
        for node in ordered
    ]


def build_order_validation(nodes: list[dict[str, Any]], timeline: list[dict[str, Any]]) -> dict[str, Any]:
    indexes = [item.get("call_index") for item in timeline]
    expected = list(range(1, len(indexes) + 1))
    preorder = [node.get("call_index") for node in flatten_nodes(nodes)]
    return {
        "node_count": len(indexes),
        "unique_call_index": len(set(indexes)) == len(indexes),
        "continuous_call_index": indexes == expected,
        "tree_preorder_matches_call_index": preorder == indexes,
    }


def build_data_capture_summary(
    nodes: list[dict[str, Any]],
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    capture_roots: tuple[str, ...],
) -> dict[str, Any]:
    flat = flatten_nodes(nodes)
    total = len(flat)
    with_diagram = 0
    with_locals = 0
    with_line_snapshots = 0
    with_any_runtime_data = 0
    limitation_counts: dict[str, int] = {}
    examples: list[dict[str, Any]] = []
    for node in flat:
        story = node.get("data_story") or {}
        if story.get("real_locals"):
            with_locals += 1
        if any(snapshot.get("event") == "line" for snapshot in node.get("local_snapshots") or []):
            with_line_snapshots += 1
        if node.get("input") or node.get("output") is not None or node.get("error") or node.get("local_snapshots"):
            with_any_runtime_data += 1
        if story.get("diagram"):
            with_diagram += 1
            continue
        for item in story.get("limitations") or ["本方法没有捕获到可证明的字段级数据处理关系"]:
            limitation_counts[str(item)] = limitation_counts.get(str(item), 0) + 1
        if len(examples) < 8:
            examples.append(
                {
                    "call_index": node.get("call_index"),
                    "module": node.get("module"),
                    "name": node.get("name"),
                    "limitations": story.get("limitations") or ["本方法没有捕获到可证明的字段级数据处理关系"],
                }
            )
    without_diagram = total - with_diagram
    percent = round((without_diagram / total) * 100, 1) if total else 0
    return {
        "total_nodes": total,
        "nodes_with_data_diagram": with_diagram,
        "nodes_with_frame_locals": with_locals,
        "nodes_with_line_snapshots": with_line_snapshots,
        "nodes_with_any_runtime_data": with_any_runtime_data,
        "python_observable_data_complete": with_any_runtime_data == total,
        "nodes_without_data_diagram": without_diagram,
        "nodes_without_data_diagram_percent": percent,
        "should_warn_user": with_any_runtime_data < total,
        "why": [
            "request-trace 会捕获方法边界上的真实 input、output 和 error。",
            "本版本已在不改业务代码的前提下升级为 line-level frame locals 捕获：每个项目方法在 call/line/return/exception 事件都会尽量抓取局部变量快照，并写入 local_snapshots / data_story.real_locals。",
            "本版本中 exclude 只用于报告展示提示，不再限制 wrapper 捕获；命中 exclude 的方法如果进入捕获根，仍会采集真实输入和输出。",
            "include 会被换算成 capture roots 后决定实际捕获根；如果真实数据处理发生在 capture roots 外，报告仍无法拿到那部分方法边界数据。",
            "如果数据存在于 C 扩展、第三方库内部、异步任务结束后的另一个执行上下文，或对象无法安全序列化，报告会保守展示可序列化字段，无法保证拿到每一个内部字节。",
            "如果一个方法只是把数据继续交给子方法，调用关系不会被画成数据处理图，因为那不等于当前方法内部真的改变了数据。",
        ],
        "how_to_get_more_data": [
            "把 include 指到项目捕获根，例如使用 src，或使用 src.runtime,src.business,src.platform；不要再把 exclude 当成捕获开关，它只负责报告展示清晰度。",
            "让关键处理方法的入参和返回值尽量是可安全序列化的 dict、list、Pydantic model 或 dataclass，避免只返回数据库连接、服务对象、runner、session 等运行时对象。",
            "如果仍缺少关键字段，优先检查这些字段是否只存在于第三方库或 C 扩展内部；普通 Python 项目函数的返回前 locals 已由本 skill 自动捕获。",
            "把关键的数据转换步骤拆成有明确入参、局部变量名和返回值的小方法；request-trace 才能在方法边界和返回前 locals 中捕获到更清晰的真实数据。",
            "当前默认已经启用 line-level trace；如果仍缺少字段，通常说明数据没有停留在 Python 局部变量、入参或返回值里，或被安全序列化策略截断。",
            "如果字段太大或被截断，可以在工具配置里提高安全序列化长度，或只对白名单字段做完整捕获。",
        ],
        "include": list(include),
        "capture_roots": list(capture_roots),
        "exclude": list(exclude),
        "exclude_semantics": "report_only",
        "limitation_counts": limitation_counts,
        "examples": examples,
    }


def render_timeline(report: dict[str, Any]) -> str:
    rows = []
    for item in visible_timeline(report):
        parent = item.get("parent_call_index")
        parent_text = f"parent #{parent}" if parent is not None else "root"
        rows.append(
            "<li>"
            f"#{html.escape(str(item.get('call_index')))} "
            f"{html.escape(str(item.get('module')))}.{html.escape(str(item.get('name')))} "
            f"({html.escape(str(item.get('type')))}, {html.escape(str(item.get('duration_ms')))}ms, {html.escape(parent_text)})"
            "</li>"
        )
    return "<ol class=\"timeline-list\">" + "\n".join(rows) + "</ol>"


def render_data_capture_warning(report: dict[str, Any]) -> str:
    summary = report.get("data_capture_summary") or {}
    if not summary.get("should_warn_user"):
        return ""
    prefixes = display_hide_prefixes(report)
    why = "".join(
        f"<li>{html.escape(sanitize_display_text(str(item), prefixes))}</li>"
        for item in summary.get("why", [])
    )
    actions = "".join(
        f"<li>{html.escape(sanitize_display_text(str(item), prefixes))}</li>"
        for item in summary.get("how_to_get_more_data", [])
    )
    examples = "".join(
        "<li>"
        f"#{html.escape(str(item.get('call_index')))} "
        f"{html.escape(sanitize_display_text(str(item.get('module')), prefixes))}.{html.escape(sanitize_display_text(str(item.get('name')), prefixes))}："
        f"{html.escape(sanitize_display_text('; '.join(str(x) for x in item.get('limitations', [])), prefixes))}"
        "</li>"
        for item in summary.get("examples", [])
        if not _matches_prefix(str(item.get("module", "")), prefixes)
    )
    return f"""
      <section class="data-capture-warning">
        <strong>数据捕获不完整：{html.escape(str(summary.get('nodes_without_data_diagram')))} / {html.escape(str(summary.get('total_nodes')))} 个方法没有生成可证明的真实数据处理图。</strong>
        <p>这些方法不是没有执行，而是本次 trace 没拿到足够的“同一方法内真实输入 → 真实输出/异常”的字段级证据。</p>
        <h3>为什么没有获取到完整数据</h3>
        <ul>{why}</ul>
        <h3>用户应该怎么改，才能得到更完整的数据</h3>
        <ul>{actions}</ul>
        <details>
          <summary>查看部分未生成数据处理图的方法</summary>
          <ul>{examples}</ul>
        </details>
      </section>
"""


def write_html(out_dir: Path, report: dict[str, Any]) -> None:
    hide_prefixes = display_hide_prefixes(report)
    display_tree = visible_report_tree(report["tree"], hide_prefixes)
    flat_nodes = sorted(flatten_nodes(display_tree), key=lambda node: node.get("call_index") or 0)
    hidden_count = len(report.get("timeline", [])) - len(visible_timeline(report))
    tree_html = "\n".join(render_html_node(node) for node in flat_nodes)
    nav_html = render_nav(display_tree)
    timeline_html = render_timeline(report)
    data_capture_warning = render_data_capture_warning(report)
    capture_roots = report.get("capture_roots") or report.get("include") or []
    content = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>Request Trace</title>
  <style>
    html, body {{ max-width: 100%; overflow-x: hidden; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; color: #202124; }}
    .layout {{ min-height: 100vh; width: 100%; overflow-x: hidden; }}
    .trace-nav {{ position: fixed; top: 0; bottom: 0; left: 0; width: 360px; height: 100vh; border-right: 1px solid #d0d7de; background: #f6f8fa; display: flex; flex-direction: column; min-width: 0; overflow: hidden; z-index: 10; }}
    .trace-nav-head {{ padding: 16px 16px 10px; border-bottom: 1px solid #d0d7de; background: #fff; }}
    .trace-nav-head h2 {{ margin: 0; font-size: 16px; }}
    .trace-toolbar {{ display: flex; gap: 8px; margin-top: 10px; }}
    .trace-search {{ min-width: 0; flex: 1; border: 1px solid #d0d7de; border-radius: 6px; padding: 7px 8px; font-size: 13px; }}
    .trace-next {{ border: 1px solid #d0d7de; border-radius: 6px; background: #fff; padding: 7px 9px; cursor: pointer; font-size: 13px; }}
    .trace-nav-scroll {{ flex: 1; min-height: 0; width: 100%; box-sizing: border-box; overflow-y: auto; overflow-x: scroll; padding: 12px 14px 18px; scrollbar-gutter: stable both-edges; }}
    .trace-nav-scroll::-webkit-scrollbar {{ width: 12px; height: 12px; }}
    .trace-nav-scroll::-webkit-scrollbar-thumb {{ background: #afb8c1; border-radius: 999px; border: 3px solid #f6f8fa; }}
    .trace-nav-scroll::-webkit-scrollbar-track {{ background: #eaeef2; }}
    .trace-nav-tree, .trace-nav-tree ol {{ list-style: none; margin: 0; padding-left: 18px; }}
    .trace-nav-tree {{ min-width: max-content; width: max-content; padding-left: 0; }}
    .trace-nav-tree li {{ margin: 4px 0; }}
    .trace-nav-link {{ display: inline-block; white-space: nowrap; text-decoration: none; color: #202124; border: 1px solid transparent; border-radius: 6px; padding: 4px 7px; font-size: 13px; background: #fff; }}
    .trace-nav-link:hover {{ border-color: #0969da; background: #ddf4ff; }}
    .trace-nav-link.search-match {{ border-color: #bf8700; background: #fff8c5; }}
    .trace-nav-link.current-match {{ border-color: #0969da; background: #ddf4ff; box-shadow: 0 0 0 2px rgba(9,105,218,.18); }}
    .trace-nav-link.entry {{ color: #137333; border-left: 4px solid #137333; }}
    .trace-nav-link.complex {{ color: #1558d6; border-left: 4px solid #1558d6; }}
    .trace-nav-link.leaf {{ color: #b3261e; border-left: 4px solid #b3261e; }}
    .trace-nav-link.report-excluded {{ opacity: .76; background: #f6f8fa; border-style: dashed; }}
    .trace-main {{ position: fixed; top: 0; right: 0; bottom: 0; left: 360px; min-width: 0; box-sizing: border-box; overflow-x: scroll; overflow-y: auto; padding: 24px; scrollbar-gutter: stable both-edges; }}
    .trace-main::-webkit-scrollbar {{ width: 12px; height: 12px; }}
    .trace-main::-webkit-scrollbar-thumb {{ background: #afb8c1; border-radius: 999px; border: 3px solid #fff; }}
    .trace-main::-webkit-scrollbar-track {{ background: #eaeef2; }}
    .trace-main-content {{ min-width: 1120px; }}
    .node-detail {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 12px; margin: 12px 0; background: #fff; }}
    .node-detail.report-excluded {{ border-style: dashed; background: #fbfbfc; }}
    .node-detail.current-match {{ border-color: #0969da; box-shadow: 0 0 0 2px rgba(9,105,218,.14); }}
    .node-detail-head {{ display: flex; gap: 12px; justify-content: space-between; align-items: baseline; border-bottom: 1px solid #d0d7de; padding-bottom: 8px; margin-bottom: 10px; }}
    .node-detail-head a {{ font-weight: 700; text-decoration: none; word-break: break-all; }}
    .node-parent {{ color: #6e7781; font-size: 12px; white-space: nowrap; }}
    .exclude-badge {{ display: inline-block; margin-left: 8px; color: #57606a; background: #f6f8fa; border: 1px dashed #8c959f; border-radius: 4px; padding: 1px 5px; font-size: 12px; white-space: nowrap; }}
    pre {{ background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 6px; padding: 12px; overflow:auto; }}
    .data-story {{ border: 1px solid #0969da; border-radius: 6px; padding: 14px; margin: 8px 0 12px; background: #f6fbff; }}
    .data-capture-warning {{ border: 2px solid #cf222e; border-radius: 6px; padding: 14px; margin: 14px 0 18px; background: #fff1f1; color: #24292f; }}
    .data-capture-warning strong {{ display: block; color: #cf222e; font-size: 18px; font-weight: 800; margin-bottom: 8px; }}
    .data-capture-warning h3 {{ color: #cf222e; font-size: 14px; margin: 12px 0 6px; }}
    .data-story h3 {{ margin: 0 0 8px; font-size: 17px; }}
    .plain-summary {{ font-size: 15px; font-weight: 600; line-height: 1.6; }}
    .story-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }}
    .data-table {{ width: 100%; border-collapse: collapse; table-layout: fixed; background: #fff; }}
    .data-table td {{ border: 1px solid #d0d7de; vertical-align: top; padding: 8px; }}
    .data-table td:first-child {{ width: 32%; }}
    .data-table pre {{ margin: 0; max-height: 180px; white-space: pre-wrap; word-break: break-word; }}
    .data-diagram {{ white-space: pre; font-size: 13px; line-height: 1.5; }}
    .steps {{ margin: 0; padding-left: 24px; }}
    .steps > li {{ margin: 10px 0; padding-bottom: 8px; border-bottom: 1px solid #d8dee4; }}
    .step-flow {{ display: flex; gap: 8px; align-items: center; margin: 6px 0; }}
    .step-flow code {{ white-space: nowrap; }}
    summary {{ cursor: pointer; font-weight: 600; line-height: 1.8; }}
    .meta {{ color: #57606a; }}
    .desc {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 12px; margin: 8px 0 10px; background: #fff; }}
    .desc-grid {{ display: grid; grid-template-columns: repeat(3, minmax(280px, 1fr)); gap: 12px 18px; }}
    h4 {{ margin: 0 0 6px; font-size: 13px; color: #57606a; }}
    p {{ margin: 0 0 8px; }}
    ul {{ margin: 0; padding-left: 18px; }}
    li {{ margin: 3px 0; }}
    code {{ background: #f6f8fa; padding: 1px 4px; border-radius: 4px; }}
    .empty, .confidence {{ color: #6e7781; font-size: 12px; }}
    .timeline-list {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 12px 12px 12px 34px; max-height: 320px; overflow: auto; background: #fff; }}
    @media (max-width: 900px) {{
      .layout {{ grid-template-columns: 1fr; }}
      .trace-nav {{ position: sticky; top: 0; bottom: auto; left: auto; width: 100%; height: 360px; border-right: 0; border-bottom: 1px solid #d0d7de; }}
      .trace-main {{ position: relative; top: auto; right: auto; bottom: auto; left: auto; width: 100%; height: auto; margin-left: 0; }}
      .trace-main-content {{ min-width: 960px; }}
    }}
  </style>
</head>
<body>
  <div class="layout">
    <aside class="trace-nav">
      <div class="trace-nav-head">
        <h2>调用链路</h2>
        <div class="trace-toolbar">
          <input id="traceSearch" class="trace-search" placeholder="搜索方法、模块或说明">
          <button id="traceNext" class="trace-next" type="button">下一个</button>
        </div>
      </div>
      <div class="trace-nav-scroll">
        {nav_html}
      </div>
    </aside>
    <main class="trace-main">
      <div class="trace-main-content">
        <h1>Request Trace</h1>
        <p class="meta">方法说明和字段流均为基于运行时与源码的推断结果，不保证 100% 精确。</p>
        <p><strong>Request:</strong> {html.escape(report['request']['method'])} {html.escape(report['request']['url'])}</p>
        <p><strong>Include:</strong> {html.escape(', '.join(report['include']))}</p>
        <p><strong>Capture roots:</strong> {html.escape(', '.join(capture_roots))}</p>
        <p><strong>Data capture:</strong> {html.escape(str(report.get('data_capture_mode', 'boundary_only')))}；捕获到返回前局部变量的方法数：{html.escape(str((report.get('data_capture_summary') or {}).get('nodes_with_frame_locals', 0)))}</p>
        <p><strong>Exclude:</strong> 已配置 {len(report['exclude'])} 个 report-only 展示规则</p>
        <p><strong>Exclude 语义:</strong> report_only，只影响 HTML/Markdown 展示，不影响真实 input/output 捕获；本报告展示已隐藏 {hidden_count} 个 exclude 命中节点，完整链路仍保留在 request_trace.json。</p>
        <p><strong>Status:</strong> {report['response']['status_code']}</p>
        {data_capture_warning}
        <details>
          <summary>按调用顺序</summary>
          {timeline_html}
        </details>
        {tree_html}
      </div>
    </main>
  </div>
  <script>
    const searchInput = document.getElementById('traceSearch');
    const nextButton = document.getElementById('traceNext');
    let matches = [];
    let matchIndex = -1;
    const normalize = (value) => (value || '').toLowerCase();
    function clearMatches() {{
      document.querySelectorAll('.trace-nav-link.search-match,.trace-nav-link.current-match,.node-detail.current-match').forEach((element) => {{
        element.classList.remove('search-match', 'current-match');
      }});
    }}
    function collectMatches() {{
      const query = normalize(searchInput.value.trim());
      clearMatches();
      matchIndex = -1;
      if (!query) {{
        matches = [];
        nextButton.textContent = '下一个';
        return;
      }}
      matches = Array.from(document.querySelectorAll('.trace-nav-tree li'))
        .filter((item) => normalize(item.dataset.search).includes(query))
        .sort((a, b) => Number(a.dataset.callIndex || 0) - Number(b.dataset.callIndex || 0));
      matches.forEach((item) => item.querySelector(':scope > .trace-nav-link')?.classList.add('search-match'));
      if (matches.length) {{
        gotoMatch(0);
      }} else {{
        nextButton.textContent = '无匹配';
      }}
    }}
    function gotoMatch(index) {{
      if (!matches.length) return;
      document.querySelectorAll('.trace-nav-link.current-match,.node-detail.current-match').forEach((element) => element.classList.remove('current-match'));
      matchIndex = ((index % matches.length) + matches.length) % matches.length;
      const item = matches[matchIndex];
      const link = item.querySelector(':scope > .trace-nav-link');
      link?.classList.add('current-match');
      link?.scrollIntoView({{ block: 'center', inline: 'center' }});
      const target = link?.getAttribute('href');
      if (target) {{
        const detail = document.querySelector(target);
        detail?.classList.add('current-match');
        detail?.scrollIntoView({{ block: 'start' }});
        history.replaceState(null, '', target);
      }}
      nextButton.textContent = `下一个 (${{matchIndex + 1}}/${{matches.length}})`;
    }}
    searchInput.addEventListener('input', collectMatches);
    searchInput.addEventListener('keydown', (event) => {{
      if (event.key === 'Enter') {{
        event.preventDefault();
        gotoMatch(matchIndex + 1);
      }}
    }});
    nextButton.addEventListener('click', () => {{
      if (!matches.length) collectMatches();
      else gotoMatch(matchIndex + 1);
    }});
  </script>
</body>
</html>
"""
    (out_dir / "request_trace.html").write_text(content, encoding="utf-8")


async def run_request(app: Any, url: str, method: str, headers: dict[str, str], payload: Any) -> tuple[int, Any]:
    import httpx

    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    base_url = f"{parsed.scheme or 'http'}://{parsed.netloc or 'testserver'}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        response = await client.request(method, path, headers=headers, json=payload)
    try:
        body = response.json()
    except Exception:
        body = response.text
    return response.status_code, body


async def amain(args: argparse.Namespace) -> int:
    global _include, _exclude, _capture_roots
    _install_import_path()
    _include = tuple(_split_csv(args.include))
    _exclude = tuple(_split_csv(args.exclude, DEFAULT_EXCLUDE))
    _capture_roots = _derive_capture_roots(_include)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    url, method, headers, payload = load_request(args)

    from src.app.bootstrap import create_app

    app = create_app()
    import_include_modules()
    patched_count = patch_loaded_modules()
    patched_count += patch_fastapi_routes(app)

    roots: list[dict[str, Any]] = []
    reset_call_index()
    roots_token = _roots_var.set(roots)
    stack_token = _stack_var.set(())
    response_status = 0
    response_body: Any = None
    request_error: dict[str, Any] | None = None
    previous_profile = install_frame_data_capture()
    try:
        response_status, response_body = await run_request(app, url, method, headers, payload)
    except Exception as exc:
        request_error = safe_serialize(exc)
        _patch_warnings.append(traceback.format_exc(limit=20))
    finally:
        restore_frame_data_capture(previous_profile)
        _roots_var.reset(roots_token)
        _stack_var.reset(stack_token)

    for node in roots:
        infer_field_flow(node)
    finalize_node_types(roots)
    enrich_descriptions(roots)
    timeline = build_timeline(roots)
    data_capture_summary = build_data_capture_summary(roots, _include, _exclude, _capture_roots)

    report = {
        "request": {
            "url": url,
            "method": method,
            "headers": safe_serialize(headers),
            "payload": safe_serialize(payload),
        },
        "include": list(_include),
        "capture_roots": list(_capture_roots),
        "data_capture_mode": "boundary_and_line_frame_locals",
        "local_snapshot_limit": MAX_LOCAL_SNAPSHOTS,
        "exclude": list(_exclude),
        "exclude_semantics": "report_only",
        "patched_count": patched_count,
        "response": {
            "status_code": response_status,
            "body": safe_serialize(response_body),
            "error": request_error,
        },
        "patch_warnings": _patch_warnings,
        "timeline": timeline,
        "tree": roots,
        "order_validation": build_order_validation(roots, timeline),
        "data_capture_summary": data_capture_summary,
    }

    write_json(out_dir, report)
    write_html(out_dir, report)
    write_markdown(out_dir, report)
    print(json.dumps({
        "out_dir": str(out_dir),
        "patched_count": patched_count,
        "capture_roots": list(_capture_roots),
        "data_capture_mode": "boundary_and_line_frame_locals",
        "exclude_semantics": "report_only",
        "status_code": response_status,
        "root_count": len(roots),
        "warning_count": len(_patch_warnings),
    }, ensure_ascii=False))
    return 1 if request_error else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=False, default="")
    parser.add_argument("--method", default="GET")
    parser.add_argument("--json-file")
    parser.add_argument("--json-inline")
    parser.add_argument("--curl-file")
    parser.add_argument("--include", required=True)
    parser.add_argument("--exclude", default=",".join(DEFAULT_EXCLUDE))
    parser.add_argument("--out-dir", required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return asyncio.run(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
