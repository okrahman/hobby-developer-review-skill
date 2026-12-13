"""Local input estimates. No tokenizer downloads or provider lookups."""

import re
from dataclasses import dataclass

from .context import evidence
from .diagnostics import ReviewFailure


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
        budget = cls(
            number("MAX_INPUT_TOKENS"),
            number("CONTEXT_WINDOW_TOKENS"),
            max(number("RESERVED_OUTPUT_TOKENS", 8192), output),
            output,
        )
        if budget.window and (not budget.maximum or budget.window <= budget.reserve):
            raise ReviewFailure(
                "CONFIGURATION_ERROR: set max_input_tokens and a context window larger than both the output reserve and limit"
            )
        return budget

    @property
    def effective(self):
        limit = min(self.maximum, self.window - self.reserve) if self.window else self.maximum
        return limit * 9 // 10

    def fit(self, budget, prompt, extra, checks, supplement, reselect):
        # Count both message contents, including JSON escaping inside user evidence.
        # The 10% margin covers framing and estimation error on a best-effort basis.
        def payload(patches):
            if supplement:
                extra["supplement"] = supplement.payload()
            return evidence(budget.mode, patches, extra, checks)

        def size(data):
            return len(prompt.encode()) + len(data.encode())

        reduced = False
        limit = self.effective * 3
        data = payload(budget.patches)
        if self.maximum and size(data) > limit:
            for key in reversed(list(extra)):
                if key != "supplement":
                    reduced = True
                    del extra[key]
                    data = payload(budget.patches)
                    if size(data) <= limit:
                        break
            while supplement and supplement.related and size(data) > limit:
                supplement.related.pop()
                supplement.notes.add("Related context reduced for input budget")
                data = payload(budget.patches)
            if supplement and size(data) > limit:
                for ticket in supplement.tickets:
                    if ticket.get("description"):
                        ticket["description"] = ""
                        supplement.notes.add("Ticket descriptions reduced for input budget")
                        data = payload(budget.patches)
                        if size(data) <= limit:
                            break
            if size(data) > limit:
                # Keep explicit acceptance criteria and check outcomes intact.
                remaining = limit - size(payload([]))
                if remaining <= 0:
                    raise ReviewFailure(
                        "INPUT_BUDGET_TOO_SMALL: increase max_input_tokens or context window"
                    )
                budget = reselect(remaining)
                data = payload(budget.patches)
            if not budget.patches or size(data) > limit:
                raise ReviewFailure(
                    "INPUT_BUDGET_TOO_SMALL: no complete hunk fits with required evidence"
                )

        budget.tokens = f"Estimated input tokens: {(size(data) + 2) // 3:,}"
        if self.maximum:
            budget.tokens += f" · Configured: {self.maximum:,} · Effective: {self.effective:,}"
            if self.window:
                budget.tokens += f" · Window: {self.window:,} · Output reserve: {self.reserve:,}"
        else:
            budget.tokens += " · Character-only limit"
        if reduced:
            budget.tokens += " · Optional context reduced for input budget"
        return budget, data
