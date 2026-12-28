# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Show each failed cluster test as an annotation of the run.

import os


def pytest_terminal_summary(terminalreporter):
    """The test and its line only: the text of a failure can hold anything."""
    if not os.getenv("GITHUB_ACTIONS"):
        return
    for kind in ("failed", "error"):
        for report in terminalreporter.stats.get(kind, []):
            place, traceback = "", getattr(report.longrepr, "reprtraceback", None)
            # The line of the test itself, rather than of the helper that raised.
            for entry in traceback.reprentries if traceback else []:
                where = getattr(entry, "reprfileloc", None)
                if where and os.path.basename(where.path) == os.path.basename(report.location[0]):
                    place = f" at line {where.lineno}"
                    break
            terminalreporter.write_line(f"::error::{kind}: {report.nodeid}{place}")
