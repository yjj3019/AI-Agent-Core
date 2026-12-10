"""Golden snapshot of what the MODEL sees: the fixed prompt texts and the schemas of the built-in tools.

A reworded notice or a changed tool description changes model behaviour without any test failing. This test fails on any
change to those texts, shows which ones changed, and passes again after a deliberate update:

    LACORE_UPDATE_GOLDEN=1 python -m unittest test_prompt_surface

Review the diff of tests/golden/prompt_surface.json in the same commit as the change. (Idea after hermes-agent's
tests/ci/test_prompt_surface.py, MIT; written from the description.)"""
import importlib
import json
import os
import pkgutil
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import lacore  # noqa: E402

GOLDEN = Path(__file__).parent / "golden" / "prompt_surface.json"
SKIP_MODULES = {"lacore.devserver", "lacore.agentbench"}              # test fixtures and task text, not model-facing prompts


def collect() -> dict:
    out: dict = {}
    for mod in sorted(pkgutil.walk_packages(lacore.__path__, "lacore."), key=lambda i: i.name):
        if mod.name in SKIP_MODULES or ".webui" in mod.name:
            continue
        try:
            m = importlib.import_module(mod.name)
        except Exception:
            continue
        for name, value in sorted(vars(m).items()):
            if name.isupper() and not name.startswith("_X") and isinstance(value, str) and len(value) >= 40 \
                    and getattr(m, "__name__", "") == mod.name:
                out[f"{mod.name}.{name}"] = value
    from lacore.context import PlanBoard, ResultVault
    from lacore.tools import ToolRegistry
    for label, spec in (("recall_result", ResultVault().tool()), ("update_plan", PlanBoard().tool())):
        out[f"tool:{label}"] = json.dumps({"description": spec.description, "parameters": spec.parameters}, sort_keys=True,
                                          ensure_ascii=False)
    return out


class PromptSurfaceTests(unittest.TestCase):
    def test_the_model_facing_text_has_not_changed_by_accident(self):
        now = collect()
        if os.environ.get("LACORE_UPDATE_GOLDEN") == "1":
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(json.dumps(now, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")
            return
        self.assertTrue(GOLDEN.exists(), "no golden file: run with LACORE_UPDATE_GOLDEN=1 and review it")
        gold = json.loads(GOLDEN.read_text("utf-8"))
        changed = sorted(k for k in set(now) | set(gold) if now.get(k) != gold.get(k))
        self.assertEqual(changed, [], "model-facing text changed: " + ", ".join(changed[:12]) +
                         "  (deliberate? rerun with LACORE_UPDATE_GOLDEN=1 and review the diff)")

    def test_the_collection_is_not_empty(self):
        self.assertGreater(len(collect()), 15)


if __name__ == "__main__":
    unittest.main()
