#!/usr/bin/env python3
import base64
import http.client
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, images, ledger

API = "https://openrouter.ai/api/v1"
CACHE_SECONDS = 6 * 3600


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def request_json(url, key="", payload=None, timeout=60, headers=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data)
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Title", "vision-skill")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    # Never replay a paid POST automatically: a timeout or 5xx can follow a billed generation.
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = exc.read().decode(errors="replace")
        if key:
            message = message.replace(key, "[redacted]")
        raise ApiError(f"HTTP {exc.code}: {message[:500]}", status=exc.code) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        message = str(exc).replace(key, "[redacted]") if key else str(exc)
        raise ApiError(f"request failed: {message}") from None


def _cached(cfg, name, refresh, fetch):
    cache = cfg.state_dir / name
    if not refresh and cache.is_file() and time.time() - cache.stat().st_mtime < CACHE_SECONDS:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (ValueError, KeyError, TypeError, OSError):
            pass
    data = fetch()
    ledger.write_json(cache, data)
    return data


def catalog(cfg, refresh=False):
    def fetch():
        return {m["id"]: m for m in request_json(f"{API}/models", timeout=90)["data"]}

    return _cached(cfg, "catalog.json", refresh, fetch)


def endpoints(cfg, refresh=False):
    # Per-model endpoint lists. tags, health status and per-endpoint prices decide whether a
    # pinned endpoint exists at all; account data policy can still reject it at call time.
    # One 404 slug (a retired model) must not empty the whole listing, so failures are collected
    # and returned; a listing with a hole is not cached, since the hole may be transient.
    cache = cfg.state_dir / "endpoints.json"
    if not refresh and cache.is_file() and time.time() - cache.stat().st_mtime < CACHE_SECONDS:
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and all(model.slug in cached for model in config.ALLOWED):
                return cached, []
        except (ValueError, OSError):
            pass
    fetched = {}
    failures = []
    for model in config.ALLOWED:
        try:
            body = request_json(f"{API}/models/{model.slug}/endpoints", cfg.api_key, timeout=60)
        except ApiError as exc:
            failures.append((model.slug, str(exc)))
            fetched[model.slug] = {}
            continue
        fetched[model.slug] = body.get("data") or {}
    if not failures:
        ledger.write_json(cache, fetched)
    return fetched, failures


def provider_block(endpoint):
    block = {"allow_fallbacks": False, "require_parameters": True}
    if endpoint:
        block["only"] = [endpoint]
    return block


def encode_images(slug, endpoint, image_paths):
    limits = config.UPLOAD_LIMITS.get((slug, endpoint), {})
    max_bytes = limits.get("image_bytes", 0)
    return [images.upload_bytes(path, max_bytes=max_bytes) for path in (image_paths or [])]


def user_message(slug, endpoint, prompt, image_paths, preloaded=None):
    content = [{"type": "text", "text": prompt}]
    encoded = preloaded if preloaded is not None else encode_images(slug, endpoint, image_paths)
    for mime, data in encoded:
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}})
    return {"role": "user", "content": content}


def build_payload(slug, endpoint, prompt, image_paths, system=None, effort="high", max_tokens=4000, schema=None, history=None, preloaded=None):
    limits = config.UPLOAD_LIMITS.get((slug, endpoint), {})
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    for turn in history or []:
        messages.append(user_message(slug, endpoint, turn["user_text"], turn.get("image_paths") or []))
        messages.append({"role": "assistant", "content": turn["assistant_text"]})
    messages.append(user_message(slug, endpoint, prompt, image_paths, preloaded=preloaded))
    payload = {"model": slug, "messages": messages, "max_tokens": max_tokens, "provider": provider_block(endpoint), "usage": {"include": True}}
    if effort != "default":
        payload["reasoning"] = {"effort": effort}
    if schema:
        payload["response_format"] = {"type": "json_schema", "json_schema": schema}
    request_bytes = len(json.dumps(payload).encode("utf8"))
    if limits.get("request_bytes", 0) and request_bytes > limits["request_bytes"]:
        raise ValueError(f"encoded request is {request_bytes} bytes, above the configured {limits['request_bytes']}-byte policy; use prep/crop or fewer images")
    return payload


def chat(cfg, payload):
    # X-OpenRouter-Metadata has the router name the provider it selected for this call.
    return request_json(f"{API}/chat/completions", cfg.api_key, payload, cfg.timeout, headers={"X-OpenRouter-Metadata": "enabled"})


def answer_of(body):
    choices = body.get("choices") or []
    message = choices[0].get("message", {}) if choices else {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(item.get("text", "") for item in content if item.get("type") == "text")
    return content, message


def routing_of(body):
    meta = body.get("openrouter_metadata") or {}
    endpoints = meta.get("endpoints") or {}
    return {
        "provider": body.get("provider"),
        "summary": meta.get("summary"),
        "strategy": meta.get("strategy"),
        "attempt": meta.get("attempt"),
        "candidates": endpoints.get("total"),
    }


def usage_record(body, slug):
    usage = body.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    cost = usage.get("cost")
    try:
        cost = float(cost)
        if not math.isfinite(cost) or cost < 0:
            cost = None
    except (TypeError, ValueError):
        cost = None
    error_obj = body.get("error")
    api_error = None
    if isinstance(error_obj, dict):
        api_error = error_obj.get("message") or json.dumps(error_obj, ensure_ascii=False)
    elif error_obj:
        api_error = str(error_obj)
    return {
        "model": slug,
        "response_model": body.get("model"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens"),
        "cost": cost,
        "cost_source": "usage.cost" if cost is not None else "unknown",
        "finish_reason": (body.get("choices") or [{}])[0].get("finish_reason"),
        "api_error": api_error,
        "provider": body.get("provider"),
        "routing": routing_of(body),
        "generation_id": body.get("id"),
    }


def credits(cfg):
    key = cfg.api_key or cfg.mgmt_key
    if not key:
        return None
    return request_json(f"{API}/credits", key, timeout=30)["data"]


def activity(cfg):
    # Account-side usage by day and model; the management key sees every account job, not just ours.
    key = cfg.mgmt_key or cfg.api_key
    if not key:
        return None
    return request_json(f"{API}/activity", key, timeout=30).get("data") or []
