"""Mutation testing of the money code; not part of the normal test run.

    python3 mutation/run.py [--jobs 4] [webhook_ledger] [ledger] [payment_events] [refunds]

Needs the locked environment (.venv) and PLATFORM_TEST_DSN, a disposable local
fixture-admin PostgreSQL.
cosmic-ray (run through ``uvx``) changes one file at a time in a throwaway copy
of this checkout, one copy per module, so the checkout itself is never touched
and several modules can run at once. Which mutants survived:
``uvx --from cosmic-ray==8.10.0 cr-report .runtime/mutation-<name>.sqlite --surviving-only``.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = "cosmic-ray==8.10.0"
NAMES = ["webhook_ledger", "ledger", "payment_events", "refunds"]
SKIPPED = shutil.ignore_patterns(".git", ".runtime", ".hypothesis", "__pycache__", "dist")


def mutate(name: str) -> str:
    """One module's run in its own copy; returns its surviving rate in percent."""
    uvx = shutil.which("uvx") or str(Path.home() / ".local/bin/uvx")
    with tempfile.TemporaryDirectory(prefix=f"mutation-{name}-") as temporary:
        tree = Path(temporary) / "tree"
        shutil.copytree(ROOT, tree, ignore=SKIPPED, symlinks=True)
        # The copy's source must win over the installed package, or every mutant would survive.
        environment = {**os.environ, "PYTHONPATH": str(tree / "src")}

        def run(*command: str) -> str:
            done = subprocess.run([uvx, "--from", TOOL, *command], cwd=tree, env=environment,
                                  capture_output=True, text=True)
            if done.returncode:
                raise RuntimeError(f"{name}: {' '.join(command[:2])} failed\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
            return done.stdout

        config = f"mutation/{name}.toml"
        session = str(ROOT / ".runtime" / f"mutation-{name}.sqlite")
        run("cosmic-ray", "baseline", config)
        run("cosmic-ray", "init", "--force", config, session)
        run("cr-filter-operators", session, config)
        run("cosmic-ray", "exec", config, session)
        return run("cr-rate", session).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", choices=[*NAMES, []])
    parser.add_argument("--jobs", type=int, default=1, choices=range(1, 5))
    args = parser.parse_args()
    if not os.environ.get("PLATFORM_TEST_DSN"):
        # Without it the database tests skip and every mutant would look like it survived.
        sys.exit("PLATFORM_TEST_DSN: a disposable local fixture-admin database is required")
    (ROOT / ".runtime").mkdir(exist_ok=True)
    names = args.names or NAMES
    with ThreadPoolExecutor(args.jobs) as pool:
        for name, survived in zip(names, pool.map(mutate, names), strict=True):
            print(f"== {name}: surviving {survived}%", flush=True)


if __name__ == "__main__":
    sys.exit(main())
