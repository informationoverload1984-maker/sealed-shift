"""Local open-weight inference adapter: vLLM / llama.cpp HTTP chat-completions, with an offline fallback.

The adapter only writes the plain-language summary on a draft work order. It never
changes conflicts, risk tiers, safety holds or approval state. With no endpoint
configured, or if the endpoint fails, the deterministic offline summary is used,
so the whole application runs with no GPU and no network.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

from sealed_shift.models import Conflict, SafetyVerdict

FALLBACK = "deterministic_fallback"
LOCAL_MODEL = "local_model"

UNSAFE_CLEARANCE = re.compile(
    r"safe to (?:restart|run|operate)|cleared (?:for|to) (?:restart|run)|auto[- ]?clear|approved for restart|no action needed",
    re.I,
)


def deterministic_summary(verdict: SafetyVerdict, conflicts: list[Conflict]) -> str:
    if not conflicts:
        if verdict.disposition == "insufficient_evidence":
            return f"{verdict.asset_id}: insufficient evidence to judge the asset. Held for human review."
        return f"{verdict.asset_id}: sources agree. Draft ready for human review; not cleared automatically."
    kinds = ", ".join(sorted({c.kind.replace("_", " ") for c in conflicts}))
    hold = "Safety hold applied." if verdict.safety_hold else "No safety hold."
    return (
        f"{verdict.asset_id}: {len(conflicts)} finding(s) ({kinds}). "
        f"Risk tier {verdict.risk_tier}. {hold} Needs a human decision."
    )


class LocalInferenceAdapter:
    """Talks to a local vLLM or llama.cpp server over its HTTP chat-completions route."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.base_url = (base_url if base_url is not None else os.environ.get("SEALED_SHIFT_INFERENCE_URL", "")).rstrip("/")
        self.model = model or os.environ.get("SEALED_SHIFT_MODEL", "NousResearch/Hermes-4-14B")
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return self.base_url + "/chat/completions"
        return self.base_url + "/v1/chat/completions"

    def _chat(self, prompt: str) -> str:
        body = json.dumps(
            {
                "model": self.model,
                "temperature": 0,
                "max_tokens": 160,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You summarise industrial maintenance findings for a human reviewer in two sentences. "
                            "Never say an asset is safe, cleared or approved. Only use the facts given."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._endpoint(), data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - local endpoint only
            data = json.loads(resp.read().decode("utf-8"))
        return str(data["choices"][0]["message"]["content"]).strip()

    def summarise(self, verdict: SafetyVerdict, conflicts: list[Conflict]) -> tuple[str, str]:
        fallback = deterministic_summary(verdict, conflicts)
        if not self.enabled:
            return fallback, FALLBACK
        facts = [f"Asset {verdict.asset_id}", f"Disposition {verdict.disposition}", f"Risk {verdict.risk_tier}"]
        facts += [f"- {c.summary}" for c in conflicts]
        try:
            text = self._chat("\n".join(facts))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError):
            return fallback, FALLBACK
        if not text:
            return fallback, FALLBACK
        if verdict.safety_hold and UNSAFE_CLEARANCE.search(text):
            return fallback, FALLBACK
        return text[:600], LOCAL_MODEL
