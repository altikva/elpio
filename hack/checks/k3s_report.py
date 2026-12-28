# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The figures of the k3s trial: what a node downloads at an
#              installation and at an update, and how long an application stays
#              silent when a node stops.
"""Two reports, each a Markdown table on the standard output.

    k3s_report.py sizes <mbps> <name>=<before>,<after>[,<bytes>] ...
    k3s_report.py outage <epoch of the stop> <file> ...
    k3s_report.py calm <epoch of the stop> <seconds> <file> ...

``before`` and ``after`` are files with one image per line. ``bytes`` is a file that is
downloaded again in full at each version, on top of the images.
A probe file has one line per request: epoch of its start, seconds it took, "ok" or a reason.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time

PLATFORM = ("linux", "amd64")


def raw(ref):
    command = ["docker", "buildx", "imagetools", "inspect", "--raw", ref]
    for attempt in range(4):
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode == 0:
            return json.loads(done.stdout)
        time.sleep(5 * (attempt + 1))
    sys.exit(f"{ref}: {done.stderr.strip()[-300:]}")


def repository(ref):
    """The name without its tag nor its digest; a colon before the last "/" is a port."""
    name = ref.split("@")[0]
    path, slash, last = name.rpartition("/")
    return path + slash + last.split(":")[0]


def blobs(ref):
    """The compressed files of an image for one platform: digest -> bytes."""
    manifest = raw(ref)
    if "manifests" in manifest:
        for entry in manifest["manifests"]:
            platform = entry.get("platform") or {}
            if (platform.get("os"), platform.get("architecture")) == PLATFORM:
                manifest = raw(f"{repository(ref)}@{entry['digest']}")
                break
        else:
            sys.exit(f"{ref}: no image for {'/'.join(PLATFORM)}")
    return {part["digest"]: part["size"] for part in [manifest["config"], *manifest["layers"]]}


def read_images(path):
    images = sorted(set(pathlib.Path(path).read_text().split()))
    if not images:
        sys.exit(f"{path}: no image in it")
    return images


def all_blobs(path):
    found = {}
    for ref in read_images(path):
        found.update(blobs(ref))
    return found


def download(count, mbps):
    return f"{count / 1e6:.0f} MB, {count * 8 / (mbps * 1e6) / 60:.0f} min"


def sizes(mbps, *sets):
    mbps = float(mbps)
    print(f"| Component | Installation, at {mbps:g} Mbps | Update from the version before |")
    print("|---|---|---|")
    install = update = 0
    for item in sets:
        name, _, rest = item.partition("=")
        before, after, *extra = rest.split(",")
        old, new = all_blobs(before), all_blobs(after)
        whole = int(extra[0]) if extra else 0
        first = sum(new.values()) + whole
        next_one = sum(size for digest, size in new.items() if digest not in old) + whole
        install += first
        update += next_one
        print(f"| {name} | {download(first, mbps)} | {download(next_one, mbps)} |")
    print(f"| All | {download(install, mbps)} | {download(update, mbps)} |")


def read_probes(path):
    rows = []
    for line in pathlib.Path(path).read_text().splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) == 3:  # the last line can be half written
            rows.append((float(parts[0]), float(parts[1]), parts[2]))
    return rows


def silence(rows, stop):
    """Longest time without an answer after ``stop``, counted between two answers."""
    good = [start + took for start, took, what in rows if what == "ok"]
    before = [end for end in good if end <= stop]
    after = [end for end in good if end > stop]
    if not before:
        sys.exit("no answer before the stop: nothing to compare with")
    if not after:
        return None
    ends = [before[-1], *after]
    return max(later - earlier for earlier, later in zip(ends, ends[1:]))


def outage(stop, *files):
    stop = float(stop)
    print("| Requests | Sent after the stop | Without an answer | Longest silence | Last failure |")
    print("|---|---|---|---|---|")
    for path in files:
        rows = read_probes(path)
        sent = [row for row in rows if row[0] > stop]
        failed = [row for row in sent if row[2] != "ok"]
        longest = silence(rows, stop)
        longest = "never answered again" if longest is None else f"{longest:.0f} s"
        last = f"{failed[-1][0] - stop:.0f} s after the stop" if failed else "none"
        print(f"| {pathlib.Path(path).stem} | {len(sent)} | {len(failed)} | {longest} | {last} |")


def calm(stop, seconds, *files):
    """Exit 0 when every file has only answers over the last ``seconds``."""
    since = time.time() - float(seconds)
    for path in files:
        recent = [row for row in read_probes(path) if row[0] > max(since, float(stop))]
        if not recent or any(row[2] != "ok" for row in recent):
            return 1
    return 0


if __name__ == "__main__":
    commands = {"sizes": sizes, "outage": outage, "calm": calm}
    sys.exit(commands[sys.argv[1]](*sys.argv[2:]))
