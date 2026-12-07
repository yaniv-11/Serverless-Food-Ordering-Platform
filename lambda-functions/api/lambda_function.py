import importlib.util
import json
import sys
from pathlib import Path


_HANDLER_DIRECTORIES = {
    "auth": "auth-login",
    "orders": "orders-api",
    "restaurants": "restaurants-api",
}
_HANDLERS = {}


def lambda_handler(event, context):
    method = (event.get("httpMethod") or "").upper()
    if method == "OPTIONS":
        return _response(200, {})

    handler_name = _handler_name(event, method)
    if handler_name is None:
        return _response(404, {"detail": "Not found"})

    return _load_handler(handler_name)(event, context)


def _handler_name(event, method):
    route = event.get("resource") or _normalized_path(event)

    if method == "POST" and route in {"/auth/login", "/auth/signup"}:
        return "auth"
    if method == "GET" and route in {"/restaurants", "/restaurants/{id}"}:
        return "restaurants"
    if method == "GET" and route.startswith("/restaurants/"):
        return "restaurants"
    if method == "POST" and route == "/orders":
        return "orders"
    if method == "GET" and route in {"/orders/user", "/orders/user/{user_id}"}:
        return "orders"
    if method == "GET" and route.startswith("/orders/user/"):
        return "orders"
    return None


def _normalized_path(event):
    path = event.get("path") or ""
    stage = (event.get("requestContext") or {}).get("stage")
    stage_prefix = f"/{stage}/" if stage else None
    if stage_prefix and path.startswith(stage_prefix):
        path = path[len(stage_prefix) - 1:]
    return path.rstrip("/") or "/"


def _load_handler(name):
    if name in _HANDLERS:
        return _HANDLERS[name]

    directory = _HANDLER_DIRECTORIES[name]
    handler_path = Path(__file__).resolve().parents[1] / directory / "lambda_function.py"
    module_name = f"_foodie_{directory.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load API handler: {name}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise

    handler = module.lambda_handler
    _HANDLERS[name] = handler
    return handler


def _response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Authorization,Content-Type",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        },
        "body": json.dumps(body),
    }