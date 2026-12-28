# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Compare the packages of an image with uv.lock.

"""Compare the packages of an image with uv.lock.

Runs inside the image, which has no copy of the lock: it is read from stdin.

    docker run --rm -i --entrypoint python <image> \\
        -c "$(cat hack/image_versions.py)" kopf < uv.lock

The arguments are packages that have to be there.
"""

import re
import sys
import tomllib
from importlib.metadata import distributions


def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def differences(lock: str, needed: list) -> list:
    locked: dict = {}
    for package in tomllib.loads(lock)["package"]:
        locked.setdefault(_name(package["name"]), set()).add(package.get("version"))
    found = {_name(d.metadata["Name"]): d.version for d in distributions()}
    wrong = [
        f"{name} is {version}, the lock has {' or '.join(sorted(locked[name]))}"
        if name in locked
        else f"{name} {version} is not in the lock"
        for name, version in sorted(found.items())
        if version not in locked.get(name, ())
    ]
    return wrong + [f"{name} is missing" for name in needed if _name(name) not in found]


if __name__ == "__main__":
    problems = differences(sys.stdin.read(), sys.argv[1:])
    print("\n".join(problems) or "the packages of the image are those of the lock")
    sys.exit(bool(problems))
