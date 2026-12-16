"""Check python-snap7 against s7-lean's conformance corpus.

Runs s7-lean's ``integration/python_snap7_consumer.py`` (standard library plus the
installed python-snap7, no Lean toolchain) from an s7-lean checkout and compares its
disagreements with ``tools/lean_conformance_known.json``:

* a disagreement that the file does not list fails the check (a regression, or a corpus
  case python-snap7 has not been reviewed against);
* a listed case that no longer disagrees also fails, so the file is kept up to date.

This is differential evidence, not a formal verification of python-snap7: the corpus is
generated from s7-lean's proved model, and neither side is the protocol specification.

    python tools/check_lean_conformance.py path/to/lean-s7
"""

import json
import re
import subprocess
import sys
from pathlib import Path

KNOWN = Path(__file__).with_name("lean_conformance_known.json")
LINE = re.compile(r"^\s*\[disagree\] (\S+): ")


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    consumer = Path(sys.argv[1]) / "integration" / "python_snap7_consumer.py"
    result = subprocess.run(
        [sys.executable, str(consumer), "--no-baseline", "--list", "disagree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(result.stdout + result.stderr, file=sys.stderr)
        return result.returncode
    summary = [line for line in result.stdout.splitlines() if line.startswith("python-snap7 ")]
    print("\n".join(summary))
    found = {match.group(1) for match in map(LINE.match, result.stdout.splitlines()) if match}
    known = set(json.loads(KNOWN.read_text(encoding="utf-8"))["disagreements"])

    new = sorted(found - known)
    fixed = sorted(known - found)
    for key in new:
        print(f"new disagreement with s7-lean's corpus: {key}", file=sys.stderr)
    for key in fixed:
        print(f"no longer disagrees, remove it from {KNOWN.name}: {key}", file=sys.stderr)
    return 1 if new or fixed else 0


if __name__ == "__main__":
    sys.exit(main())
