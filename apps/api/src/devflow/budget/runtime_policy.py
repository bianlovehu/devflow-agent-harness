# 文件用途：统一服务端运行上限与带来源的保守模型报价。
from decimal import ROUND_UP, Decimal
from urllib.parse import urlsplit

from devflow.core.errors import DomainError

POLICY_VERSION = "runtime-budget-v3"
PUBLIC_PR_EVAL_POLICY = "public-pr-tokens-v1"
PUBLIC_PR_EVAL_TOKENS = 1_500_000
MAX_INPUT_TOKENS = 120000
MAX_OUTPUT_TOKENS = 32000
MAX_TOTAL_TOKENS = 1000000
MAX_MODEL_CALLS = 15
MAX_TOOL_CALLS = 36
MAX_TIMEOUT_SECONDS = 1200
MAX_MODEL_SECONDS = 180
REPEAT_LIMIT = 3
MONEY_QUANTUM = Decimal("0.00000001")


def limits():
    return {
        "input_tokens": MAX_INPUT_TOKENS,
        "output_tokens": MAX_OUTPUT_TOKENS,
        "total_tokens": MAX_TOTAL_TOKENS,
        "model_calls": MAX_MODEL_CALLS,
        "tool_calls": MAX_TOOL_CALLS,
        "timeout_seconds": MAX_TIMEOUT_SECONDS,
        "model_timeout_seconds": MAX_MODEL_SECONDS,
        "repeat_limit": REPEAT_LIMIT,
    }


def public_pr_eval_budget():
    return {
        "max_model_calls": None,
        "max_tool_calls": None,
        "max_total_tokens": PUBLIC_PR_EVAL_TOKENS,
        "timeout_seconds": MAX_TIMEOUT_SECONDS,
    }


def pricing(provider, model, base_url):
    host = urlsplit(base_url).hostname or ""
    beijing = host == "dashscope.aliyuncs.com" or host.endswith(".cn-beijing.maas.aliyuncs.com")
    known = {
        "deepseek-v4.1-flash": ("2", "8", "2026-11-04", "deepseek-v4-1-flash"),
        "deepseek-v4.1-flash-1017": ("2", "8", "2026-11-24", "model-pricing"),
        "deepseek-v4-pro-0813": ("9", "27", "2026-11-24", "deepseek-v4-pro"),
    }
    if provider != "aliyun" or model not in known or not beijing:
        raise DomainError(
            422, "pricing_not_configured", "当前模型或地域没有已核查报价，真实请求未发送"
        )
    input_rate, output_rate, verified_on, model_page = known[model]
    return {
        "version": f"aliyun-beijing-{model}-{verified_on}",
        "provider": provider,
        "model": model,
        "region": "cn-beijing",
        "currency": "CNY",
        "input_per_million": input_rate,
        "output_per_million": output_rate,
        "source": f"https://help.aliyun.com/zh/model-studio/{model_page}",
        "verified_on": verified_on,
        "basis": "忙时目录价；不抵扣缓存、优惠或免费额度",
    }


def cost(input_tokens, output_tokens, quote):
    return (
        (
            Decimal(input_tokens) * Decimal(quote["input_per_million"])
            + Decimal(output_tokens) * Decimal(quote["output_per_million"])
        )
        / Decimal(1000000)
    ).quantize(MONEY_QUANTUM, rounding=ROUND_UP)
