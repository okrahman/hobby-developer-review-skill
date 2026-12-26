"""Local input estimates. No tokenizer downloads or provider lookups."""

import re
from dataclasses import dataclass

from .context import OMIT_CHECKS, evidence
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

    def fit(self, budget, prompt, extra, checks, supplement, reselect, *, synthesis_bytes=0):
        # The 10% margin covers framing and estimation error on a best-effort basis.
        instruction_size = len(prompt.encode()) + synthesis_bytes
        limit = self.effective * 3
        bounded = bool(self.maximum or self.window)
        capacity = 0
        if synthesis_bytes:
            # Each independent pass gets the same allowance for serialized findings.
            capacity = min(12_000, limit // 16) if bounded else 12_000

        omit_checks = isinstance(checks, type(OMIT_CHECKS))

        def payload(patches):
            return evidence(budget.mode, patches, extra, OMIT_CHECKS if omit_checks else checks)

        def size(data):
            return instruction_size + len(data.encode())

        reduced = False
        data = payload(budget.patches)
        if bounded and size(data) + 2 * capacity > limit:
            reduced = True
            # Fit the diff before packing optional items into the remaining space.
            candidates = extra.copy()
            extra.clear()
            sampled = checks
            checks = None
            bare = size(payload([]))
            if bare >= limit:
                raise ReviewFailure(
                    "INPUT_BUDGET_TOO_SMALL: increase max_input_tokens or context window"
                )
            available = limit - bare - 2 * capacity
            if available > 0 and size(payload(budget.patches)) - bare > available:
                budget = reselect(available)
            if capacity and (available <= 0 or not budget.patches):
                # Reclaim the reserve before giving up on the diff. Split the
                # bytes left after fitting a usable patch between both passes.
                budget = reselect(limit - bare)
                capacity = (limit - size(payload(budget.patches))) // 2
            patch_cost = size(payload(budget.patches)) - bare

            def fits():
                return size(payload([])) + patch_cost + 2 * capacity <= limit

            def try_item(key, value):
                extra[key] = value
                if fits():
                    return True
                del extra[key]
                return False

            def try_supplement():
                # Keep host diagnostics separate from the model payload.
                content = supplement.payload()
                content["limitations"] = []
                previous = extra.pop("supplement", None)
                if try_item("supplement", content):
                    return True
                if previous is not None:
                    extra["supplement"] = previous
                return False

            if supplement:
                related = supplement.related
                supplement.related = []
                descriptions = [ticket.pop("description", "") for ticket in supplement.tickets]
                supplement.omitted.update(k for t in supplement.tickets for k in t["criteria"])
                for ticket in supplement.tickets:
                    for key in ticket["criteria"]:
                        supplement.omitted.remove(key)
                        if not try_supplement():
                            supplement.omitted.add(key)
                            supplement.notes.add("Criteria omitted for input budget")

            for key in ("base_guidance_excerpt", "profile"):
                if key in candidates:
                    try_item(key, candidates.pop(key))

            def add_related(docs):
                for item in related:
                    if (item["kind"] == "doc") == docs:
                        supplement.related.append(item)
                        if not try_supplement():
                            supplement.notes.add("Related context reduced for input budget")
                            if item.get("setup"):
                                # Keep the longest complete, already-redacted prefix that fits.
                                lines = item["text"].split("\n")
                                low, high = 0, len(lines) - 1
                                while low < high:
                                    mid = (low + high + 1) // 2
                                    item["text"] = "\n".join(lines[:mid])
                                    if try_supplement():
                                        low = mid
                                    else:
                                        high = mid - 1
                                item["text"] = "\n".join(lines[:low])
                                if item["text"].strip():
                                    continue
                            supplement.related.pop()

            if supplement:
                add_related(False)
            for key, value in candidates.items():
                if key not in ("supplement", "configured_test_commands_unverified"):
                    try_item(key, value)
            checks = sampled
            if not fits() and not omit_checks:
                checks = None
                budget.ci_omitted = True
            if supplement:
                add_related(True)
                for ticket, description in zip(supplement.tickets, descriptions, strict=True):
                    if description:
                        ticket["description"] = description
                        if not try_supplement():
                            del ticket["description"]
                            supplement.notes.add("Ticket descriptions reduced for input budget")
            data = payload(budget.patches)
            if not budget.patches or size(data) + 2 * capacity > limit:
                raise ReviewFailure("INPUT_BUDGET_TOO_SMALL: no usable excerpt fits")
        budget.estimated = (size(data) + 2 * capacity + 2) // 3
        budget.tokens = f"Estimated input tokens: {budget.estimated:,}"
        if synthesis_bytes:
            budget.tokens += " per request including synthesis reserve"
        if bounded:
            budget.tokens += f" · Configured: {self.maximum:,} · Effective: {self.effective:,}"
        if self.window:
            budget.tokens += f" · Window: {self.window:,} · Output reserve: {self.reserve:,}"
        else:
            budget.tokens += " · Model capacity unverified. Provider may reject large inputs."
        if reduced:
            budget.tokens += " · Optional context reduced for input budget"
        if budget.ci_omitted:
            budget.tokens += " · CI reported separately"
        return budget, data, capacity
