"""Instrumented LLM call wrapper — captures tokens, latency, cost, errors."""

import hashlib
import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.request as urllib_req
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from api.resilience import CircuitBreaker
from api.metrics import llm_calls_total, llm_call_duration, llm_tokens_total

logger = logging.getLogger("stargate.llm")

LLM_URL = os.environ.get(
    "STARGATE_LITELLM_URL",
    "",
)
LLM_API_KEY = os.environ.get("STARGATE_LITELLM_API_KEY", "")
if not LLM_API_KEY:
    logger.warning("STARGATE_LITELLM_API_KEY not set — LLM calls will fail")
LLM_MODEL = os.environ.get("STARGATE_LLM_MODEL", "granite-3-2-8b-instruct")
SSL_VERIFY = os.environ.get("STARGATE_SSL_VERIFY", "true").lower() != "false"

COST_PER_1K_PROMPT = float(os.environ.get("STARGATE_LLM_COST_PROMPT", "0.003"))
COST_PER_1K_COMPLETION = float(os.environ.get("STARGATE_LLM_COST_COMPLETION", "0.006"))

_MODEL_PRICES_ENV = "STARGATE_LLM_PRICES"


def _parse_model_prices(raw: str) -> Dict[str, Tuple[float, float]]:
    """Parse the per-model price table from STARGATE_LLM_PRICES.

    Format: a JSON object mapping a model name (or a name prefix, so a dated
    deployment id like `claude-sonnet-4-6@2026-01-01` matches its family) to
    `[prompt, completion]` in USD per 1,000 tokens. An empty or malformed value
    yields `{}`, so every model falls back to the flat
    STARGATE_LLM_COST_PROMPT/COMPLETION rate — the behaviour before the table
    existed. Bad input is logged, never raised: pricing must not be able to
    take the LLM path down.
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Ignoring malformed %s: not JSON", _MODEL_PRICES_ENV)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Ignoring malformed %s: expected an object", _MODEL_PRICES_ENV)
        return {}
    prices: Dict[str, Tuple[float, float]] = {}
    for name, value in parsed.items():
        try:
            prompt_rate, completion_rate = value
            prices[str(name).lower()] = (float(prompt_rate), float(completion_rate))
        except (TypeError, ValueError):
            logger.warning("Ignoring malformed price for %r in %s", name, _MODEL_PRICES_ENV)
    return prices


def model_price(model: str) -> Tuple[float, float]:
    """(prompt, completion) USD per 1,000 tokens for `model`.

    Longest prefix wins, so `claude-sonnet-4-6@20260101` takes the
    `claude-sonnet-4-6` entry over a broader `claude` one. With no table
    configured every model prices at the flat default — one rate for all
    models, which is what the code did before the table existed.
    """
    prices = _parse_model_prices(os.environ.get(_MODEL_PRICES_ENV, ""))
    if model:
        target = model.lower()
        matches = [(k, v) for k, v in prices.items() if target.startswith(k)]
        if matches:
            return max(matches, key=lambda kv: len(kv[0]))[1]
    return (COST_PER_1K_PROMPT, COST_PER_1K_COMPLETION)


def estimate_cost(model: str, prompt_tokens, completion_tokens) -> Optional[float]:
    """USD estimate for one call, or None when the provider reported no usage."""
    if prompt_tokens is None or completion_tokens is None:
        return None
    prompt_rate, completion_rate = model_price(model)
    return (prompt_tokens / 1000) * prompt_rate + (completion_tokens / 1000) * completion_rate


_circuit = CircuitBreaker(failure_threshold=5, cooldown_seconds=60, name="llm")

_prompt_cache: Dict[str, Dict] = {}
PROMPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "prompts")


def load_prompt(name: str) -> Dict:
    """Load a versioned prompt from prompts/{name}.yaml."""
    if name in _prompt_cache:
        return _prompt_cache[name]
    import yaml
    path = os.path.join(PROMPTS_DIR, f"{name}.yaml")
    if not os.path.exists(path):
        logger.warning(f"Prompt file not found: {path}")
        return {}
    with open(path) as f:
        prompt = yaml.safe_load(f)
    _prompt_cache[name] = prompt
    logger.info(f"Loaded prompt '{name}' v{prompt.get('version', '?')}")
    return prompt


def load_prompt_with_variants(name: str, prompts_dir: Optional[str] = None) -> Dict:
    """Load a prompt with optional A/B variant selection.

    Checks STARGATE_PROMPT_VARIANTS_{NAME} env var for weighted variant config.
    Format: "1.0:80,1.1:20" (version:weight pairs).
    If not set, loads the default prompt.
    """
    import random
    import yaml
    pdir = prompts_dir or PROMPTS_DIR
    env_key = f"STARGATE_PROMPT_VARIANTS_{name.upper().replace('-', '_')}"
    variants_str = os.environ.get(env_key)

    if not variants_str:
        path = os.path.join(pdir, f"{name}.yaml")
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return yaml.safe_load(f)

    pairs = []
    for item in variants_str.split(","):
        parts = item.strip().split(":")
        if len(parts) == 2:
            version = parts[0].strip()
            weight = int(parts[1].strip())
            pairs.append((version, weight))

    if not pairs:
        path = os.path.join(pdir, f"{name}.yaml")
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return yaml.safe_load(f)

    total_weight = sum(w for _, w in pairs)
    roll = random.randint(1, max(total_weight, 1))
    cumulative = 0
    selected_version = pairs[0][0]
    for version, weight in pairs:
        cumulative += weight
        if roll <= cumulative:
            selected_version = version
            break

    default_version = None
    default_path = os.path.join(pdir, f"{name}.yaml")
    if os.path.exists(default_path):
        with open(default_path) as f:
            default_data = yaml.safe_load(f)
            default_version = default_data.get("version")
        if selected_version == default_version:
            return default_data

    variant_path = os.path.join(pdir, f"{name}-v{selected_version}.yaml")
    if os.path.exists(variant_path):
        with open(variant_path) as f:
            return yaml.safe_load(f)

    if os.path.exists(default_path):
        with open(default_path) as f:
            return yaml.safe_load(f)
    return {}


def call_llm(
    endpoint: str,
    messages: List[Dict],
    max_tokens: int = 300,
    temperature: float = 0.1,
    timeout: int = 30,
    context: Optional[Dict] = None,
    db: Optional[Session] = None,
    prompt_version: Optional[str] = None,
    model: Optional[str] = None,
    response_format: Optional[Dict] = None,
    thinking_token_budget: Optional[int] = None,
) -> Dict:
    ctx = context or {}

    if not LLM_URL:
        return {
            "content": "", "success": False, "metric_id": None, "latency_ms": 0,
            "usage": {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None, "cost_estimate": None},
            "finish_reason": None, "error": "STARGATE_LITELLM_URL not configured",
        }

    prompt_text = json.dumps(messages)
    prompt_hash = hashlib.sha256(prompt_text.encode()).hexdigest()

    if not _circuit.check():
        return {
            "content": "", "success": False, "metric_id": None, "latency_ms": 0,
            "usage": {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None, "cost_estimate": None},
            "finish_reason": None, "error": "Circuit open — LLM temporarily unavailable",
        }

    use_model = model or LLM_MODEL
    payload: Dict = {
        "model": use_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if "qwen" in use_model.lower():
        # Raw HTTP JSON, not an SDK invocation: extension fields belong on
        # the wire directly. A template flag is not proof thinking is disabled.
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if response_format is not None:
        payload.update(response_format=response_format, num_retries=0, max_retries=0, fallbacks=[])
    if thinking_token_budget is not None:
        if type(thinking_token_budget) is not int or not 0 <= thinking_token_budget < max_tokens:
            raise ValueError("invalid_thinking_token_budget")
        payload["thinking_token_budget"] = thinking_token_budget
    body = json.dumps(payload).encode()

    ssl_ctx = ssl.create_default_context()
    if not SSL_VERIFY:
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    req = urllib_req.Request(
        LLM_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
        },
    )

    start = time.time()
    success = False
    content = ""
    finish_reason = None
    prompt_tokens = None
    completion_tokens = None
    total_tokens = None
    reasoning_tokens = None
    reasoning_present = None
    error_type = None
    error_message = None

    try:
        with urllib_req.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            llm_data = json.loads(resp.read())

        choices = llm_data.get("choices", [{}])
        content = choices[0].get("message", {}).get("content", "") if choices else ""
        finish_reason = choices[0].get("finish_reason") if choices else None

        usage = llm_data.get("usage", {})
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        total_tokens = usage.get("total_tokens")
        details = usage.get("completion_tokens_details") or {}
        reported_reasoning = details.get("reasoning_tokens")
        if type(reported_reasoning) is int and reported_reasoning >= 0:
            reasoning_tokens = reported_reasoning
        message = choices[0].get("message", {}) if choices else {}
        reasoning_present = bool(message.get("reasoning_content") or message.get("reasoning"))

        success = True
        _circuit.record_success()

    except urllib.error.URLError as e:
        error_type = "timeout" if "timed out" in str(e) else "connection_error"
        error_message = str(e)[:500]
        _circuit.record_failure()
        logger.warning(f"LLM call failed ({endpoint}): {error_type} — {error_message}")
    except json.JSONDecodeError as e:
        error_type = "parse_error"
        error_message = str(e)[:500]
        logger.warning(f"LLM response parse failed ({endpoint}): {error_message}")
    except (TimeoutError, ConnectionError, OSError) as e:
        error_type = "network_error"
        error_message = str(e)[:500]
        _circuit.record_failure()
        logger.warning(f"LLM network error ({endpoint}): {error_message}")

    latency_ms = int((time.time() - start) * 1000)

    llm_calls_total.labels(endpoint=endpoint, success=str(success).lower()).inc()
    llm_call_duration.labels(endpoint=endpoint).observe(latency_ms / 1000)
    if prompt_tokens:
        llm_tokens_total.labels(endpoint=endpoint, type="prompt").inc(prompt_tokens)
    if completion_tokens:
        llm_tokens_total.labels(endpoint=endpoint, type="completion").inc(completion_tokens)

    cost_estimate = estimate_cost(use_model, prompt_tokens, completion_tokens)

    metric_id = None
    if db:
        try:
            from db.models import LLMMetric
            metric = LLMMetric(
                endpoint=endpoint,
                model=use_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_estimate=cost_estimate,
                latency_ms=latency_ms,
                success=success,
                finish_reason=finish_reason,
                error_type=error_type,
                error_message=error_message,
                prompt_hash=prompt_hash,
                response_preview=content if content else None,
                lab_code=ctx.get("lab_code"),
                cluster_name=ctx.get("cluster_name"),
                failure_class=ctx.get("failure_class"),
                confidence=ctx.get("confidence"),
                prompt_version=prompt_version,
                called_at=datetime.now(timezone.utc),
            )
            db.add(metric)
            db.commit()
            metric_id = metric.id
        except Exception as e:
            logger.warning(f"Failed to persist LLM metric: {e}")

    log_msg = f"LLM {endpoint}: {latency_ms}ms, tokens={total_tokens or '?'}, success={success}"
    if cost_estimate:
        log_msg += f", cost=${cost_estimate:.4f}"
    logger.info(log_msg)

    return {
        "content": content,
        "success": success,
        "metric_id": metric_id,
        "latency_ms": latency_ms,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "reasoning_tokens": reasoning_tokens,
            "cost_estimate": cost_estimate,
        },
        "reasoning_present": reasoning_present,
        "finish_reason": finish_reason,
        "error": error_message if not success else None,
    }
