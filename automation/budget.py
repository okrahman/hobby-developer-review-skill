"""Local input estimates. No tokenizer downloads or provider lookups."""

import re
from dataclasses import dataclass

from .context import evidence
from .diagnostics import ReviewFailure
from .models import lookup


@dataclass(frozen=True)
class InputBudget:
    maximum: int
    window: int
    reserve: int
    output_limit: int = 0

    @classmethod
    def load(cls, config):
        def number(name, default=0):
            raw = str(config.get(name, default))
            if not re.fullmatch(r"[0-9]{1,12}", raw):
                raise ReviewFailure(f"CONFIGURATION_ERROR: {name} must be a nonnegative integer")
            return int(raw)

        output = number("MAX_OUTPUT_TOKENS")
        maximum = number("MAX_INPUT_TOKENS")
        window = number("CONTEXT_WINDOW_TOKENS")
        number("MAX_DIFF_CHARS")
        if not 1 <= number("MODEL_TIMEOUT_SECONDS", 600) <= 1200:
            raise ReviewFailure("CONFIGURATION_ERROR: model timeout must be 1 to 1200 seconds")
        model = lookup(config)
        if model:
            maximum = min(maximum or model.inputs, model.inputs)
            window = min(window or model.window, model.window)
        budget = cls(maximum, window, max(number("RESERVED_OUTPUT_TOKENS", 8192), output), output)
        if window and window <= budget.reserve:
            raise ReviewFailure(
                "CONFIGURATION_ERROR: context window must exceed the output reserve and limit"
            )
        return budget

    @property
    def effective(self):
        limit = self.maximum
        if self.window:
            limit = min(limit or self.window, self.window - self.reserve)
        return limit * 9 // 10

    def fit(self, budget, prompt, extra, checks, supplement, reselect):
        # Count both message contents, including JSON escaping inside user evidence.
        # The 10% margin covers framing and estimation error on a best-effort basis.
        instruction_size = len(prompt.encode())
        limit = self.effective * 3

        def payload(patches):
            return evidence(budget.mode, patches, extra, checks)

        def size(data):
            return instruction_size + len(data.encode())

        reduced = False
        bounded = bool(self.maximum or self.window)
        data = payload(budget.patches)
        if bounded and size(data) > limit:
            reduced = True
            patch_cost = size(data) - size(payload([]))

            def too_big():
                return size(payload([])) + patch_cost > limit

            def refresh():
                extra["supplement"] = supplement.payload()

            if supplement:
                for ticket in reversed(supplement.tickets):
                    if too_big() and ticket.get("description"):
                        ticket["description"] = ""
                        supplement.notes.add("Ticket descriptions reduced for input budget")
                        refresh()
                for item in list(reversed(supplement.related)):
                    if too_big() and item["kind"] == "doc":
                        supplement.related.remove(item)
                        supplement.notes.add("Related context reduced for input budget")
                        refresh()
            if too_big() and checks:
                checks = None
                budget.ci_omitted = True
            for key in reversed(list(extra)):
                if key not in ("base_guidance_excerpt", "profile", "supplement") and too_big():
                    del extra[key]
            if supplement:
                while supplement.related and too_big():
                    supplement.related.pop()
                    supplement.notes.add("Related context reduced for input budget")
                    refresh()
            for key in ("profile", "base_guidance_excerpt"):
                if too_big():
                    extra.pop(key, None)
            if supplement:
                for ticket in reversed(supplement.tickets):
                    for key in reversed(ticket["criteria"]):
                        if too_big():
                            supplement.omitted.add(key)
                            supplement.notes.add("Criteria omitted for input budget")
                            refresh()
                if too_big():
                    extra.pop("supplement", None)
            if too_big():
                remaining = limit - size(payload([]))
                if remaining <= 0:
                    raise ReviewFailure(
                        "INPUT_BUDGET_TOO_SMALL: increase max_input_tokens or context window"
                    )
                selected = reselect(remaining)
                selected.ci_omitted = budget.ci_omitted
                budget = selected
            data = payload(budget.patches)
            if not budget.patches or size(data) > limit:
                raise ReviewFailure("INPUT_BUDGET_TOO_SMALL: no usable excerpt fits")
        budget.estimated = (size(data) + 2) // 3
        budget.tokens = f"Estimated input tokens: {budget.estimated:,}"
        if bounded:
            budget.tokens += f" · Configured: {self.maximum:,} · Effective: {self.effective:,}"
        if self.window:
            budget.tokens += f" · Window: {self.window:,} · Output reserve: {self.reserve:,}"
        else:
            budget.tokens += " · Model capacity unverified"
        if reduced:
            budget.tokens += " · Optional context reduced for input budget"
        if budget.ci_omitted:
            budget.tokens += " · CI reported separately"
        return budget, data
