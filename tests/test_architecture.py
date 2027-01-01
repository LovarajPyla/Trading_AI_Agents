"""Architecture guard test proving domain/ has zero infra, framework, DB, LLM, or wall-clock imports."""

from __future__ import annotations

import ast
from pathlib import Path

DOMAIN_DIR = Path(__file__).resolve().parents[1] / "src" / "trading_firm" / "domain"

FORBIDDEN_IMPORTS = {
    "sqlite3",
    "pydantic",
    "yaml",
    "httpx",
    "requests",
    "fastapi",
    "starlette",
    "uvicorn",
    "typer",
    "rich",
    "os",
    "pathlib",
    "time",
    "anthropic",
    "openai",
    "google",
    "pandas",
    "numpy",
}


def test_domain_has_no_forbidden_imports_or_wall_clock_calls() -> None:
    py_files = sorted(DOMAIN_DIR.glob("*.py"))
    assert py_files, "Expected domain/*.py files"

    for path in py_files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in FORBIDDEN_IMPORTS, (
                        f"{path.name}: forbidden import '{alias.name}'"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in FORBIDDEN_IMPORTS, (
                    f"{path.name}: forbidden import from '{node.module}'"
                )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "now"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "datetime"
            ):
                raise AssertionError(
                    f"{path.name}:{node.lineno}: forbidden datetime.now() call; inject ClockPort"
                )


def test_domain_uses_no_float_annotations_or_calls() -> None:
    # Only error_timestamps_mono uses float (monotonic seconds, never money/prices/rates).
    money_modules = ["costs.py", "risk_checks.py", "order_gate.py", "auth.py", "holdout.py"]
    for name in money_modules:
        path = DOMAIN_DIR / name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "float":
                raise AssertionError(f"{name}:{node.lineno}: use Decimal, not float")


FORBIDDEN_LEGACY_MODULES = (
    "trading_firm.control.order_gate",
    "trading_firm.control.kill_switch",
    "trading_firm.control.audit_log",
    "trading_firm.broker.paper",
)


def test_no_legacy_control_or_paper_broker_imports() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for base in (repo_root / "src", repo_root / "tests"):
        for path in sorted(base.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(FORBIDDEN_LEGACY_MODULES), (
                            f"{path}: forbidden legacy import '{alias.name}'"
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert not node.module.startswith(FORBIDDEN_LEGACY_MODULES), (
                        f"{path}: forbidden legacy import from '{node.module}'"
                    )


FORBIDDEN_SYNTHETIC_MODULES = (
    "trading_firm.data.sample_data",
    "tests.fixtures.synthetic_market_data",
)


def test_no_synthetic_data_imports_in_production_src() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    for path in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(FORBIDDEN_SYNTHETIC_MODULES), (
                        f"{path}: forbidden synthetic data import '{alias.name}' in src/"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(FORBIDDEN_SYNTHETIC_MODULES), (
                    f"{path}: forbidden synthetic data import from '{node.module}' in src/"
                )

