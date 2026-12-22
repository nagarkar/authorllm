"""Direct pin for Codex image renders skipping the API timeout (#723).

A Codex render is a full agent turn. Applying `[llm] timeout_seconds`
(default 120) kills billed work; `generate_image` must pass `timeout=None`
for `codex/…` so llmlm's longer wait applies, and keep the configured
timeout for every other model.

Hermetic: patches the shared image call and budget/usage; no network.
Run: python3 tests/test_codex_image_timeout.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import llm

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    captured: list[dict] = []

    def fake_generate(model, prompt, images=None, size=None, timeout=120, key=None):
        captured.append({"model": model, "timeout": timeout})
        return b"png"

    config = {"llm": {"timeout_seconds": 120}}
    with mock.patch("llmlm.images.generate_image", fake_generate), \
            mock.patch("authorlm.budget.gate"), \
            mock.patch("authorlm.usage.record_image"), \
            mock.patch("authorlm.llm.vendor_key", return_value="k"):
        llm.generate_image(config, "a herdsman", model="codex/gpt-image")
        llm.generate_image(config, "a herdsman", model="gemini/image")

    check("two image calls were made", len(captured) == 2, captured)
    check("a Codex render gets timeout=None (llmlm's longer wait)",
          captured[0]["model"].startswith("codex/")
          and captured[0]["timeout"] is None, captured[0])
    check("a non-Codex render keeps the configured API timeout",
          captured[1]["timeout"] == 120, captured[1])

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
