"""Standard text rates per million tokens. No provider lookups at runtime."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Model:
    window: int
    inputs: int
    outputs: int
    verified: str

    def estimate(self, inputs, outputs, cached=0, writes=0):
        long = inputs > 272_000
        cost = (inputs - cached - writes) * 2 + cached * Decimal("0.10") + writes * Decimal("2.50")
        return (cost * (2 if long else 1) + outputs * (15 if long else 10)) / 1_000_000


# https://developers.openai.com/api/docs/models/gpt-6.2-sol
REGISTRY = {
    ("https://api.openai.com/v1", "gpt-6.2-sol"): Model(1050000, 922000, 128000, "2026-12-14")
}


def lookup(config):
    return REGISTRY.get((config.get("API_BASE_URL", "").rstrip("/"), config.get("MODEL")))


def preview(model, inputs, outputs, summary, turns=1):
    if not model:
        summary("- Projected cost unavailable")
        return
    summary(
        f"- Projected input per request: ${model.estimate(inputs, 0):.4f} · Illustrative output: ${model.estimate(inputs, outputs) - model.estimate(inputs, 0):.4f} · Projected review ({turns} requests): ${turns * model.estimate(inputs, outputs):.4f} (uncached standard rates, verified {model.verified})"
    )


def estimated_cost(amount, cached, writes):
    if amount is None:
        return "Estimated cost unavailable"
    label = f"Estimated cost: ${amount:.4f}"
    if cached is None or writes is None:
        label += " (assumes zero for unreported cache counts)"
    return label


@dataclass
class UsageTotals:
    reported: int = 0
    inputs: int = 0
    outputs: int = 0
    cached: int | None = 0
    writes: int | None = 0
    cost: Decimal | None = Decimal(0)

    def add(self, inputs, outputs, cached, writes, cost):
        self.reported += 1
        self.inputs += inputs
        self.outputs += outputs
        # A missing count on any pass makes that total unknown.
        self.cached = None if self.cached is None or cached is None else self.cached + cached
        self.writes = None if self.writes is None or writes is None else self.writes + writes
        self.cost = None if self.cost is None or cost is None else self.cost + cost

    def report(self, passes):
        if self.reported != passes:
            return "**Total** · Token usage and estimated cost unavailable for one or more passes"
        cached = "unavailable" if self.cached is None else f"{self.cached:,}"
        writes = "unavailable" if self.writes is None else f"{self.writes:,}"
        cost = estimated_cost(self.cost, self.cached, self.writes)
        return (
            f"**Total** · Input tokens: {self.inputs:,} · Cache reads: {cached} · "
            f"Cache writes: {writes} · Output tokens: {self.outputs:,} · {cost}"
        )


def usage_report(config, usage, summary, *, totals=None):
    unavailable = "Estimated cost unavailable"
    if not isinstance(usage, dict):
        return unavailable
    # https://openrouter.ai/docs/guides/guides/usage-accounting
    charge = usage.get("cost")
    if (
        config.get("API_BASE_URL", "").rstrip("/") == "https://openrouter.ai/api/v1"
        and type(charge) in (int, float)
        and 0 <= charge < 10**9
    ):
        summary(f"- OpenRouter reported charge (USD credits): ${Decimal(str(charge)):.4f}")
    model = lookup(config)
    if model:
        summary(f"- OpenAI standard text rates verified {model.verified} (30m cache writes)")
    inputs = usage.get("prompt_tokens", usage.get("input_tokens"))
    outputs = usage.get("completion_tokens", usage.get("output_tokens"))
    details = usage.get("prompt_tokens_details", usage.get("input_tokens_details", {}))
    if not isinstance(details, dict):
        return unavailable
    cached = details.get("cached_tokens", 0)
    writes = details.get("cache_write_tokens", 0)
    if (
        not all(type(x) is int and 0 <= x < 10**12 for x in (inputs, outputs, cached, writes))
        or cached + writes > inputs
    ):
        return unavailable
    if usage.get("total_tokens", inputs + outputs) != inputs + outputs:
        return unavailable
    # Price each pass before summing. Long-context rates apply per request.
    estimate = model.estimate(inputs, outputs, cached, writes) if model else None
    reported_cached = details.get("cached_tokens")
    reported_writes = details.get("cache_write_tokens")
    if totals is not None:
        totals.add(inputs, outputs, reported_cached, reported_writes, estimate)
    cost = estimated_cost(estimate, reported_cached, reported_writes)
    cache = f" · Cached: {cached:,}" if "cached_tokens" in details else ""
    if "cache_write_tokens" in details:
        cache += f" · Cache writes: {writes:,}"
    return f"Input tokens: {inputs:,}{cache} · Output tokens: {outputs:,} · {cost}"
