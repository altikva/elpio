#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A stateful program that keeps a count on its volume, stopped and
#              woken ten times, two of them brutally: nothing lost, never two
#              copies, its settings untouched. Then what an idle cluster asks
#              for. Plain Kubernetes objects only.
#
#   PRODUCT_DIR=. hack/checks/sleeping-pod.sh
#
# Needs docker, kind, kubectl, helm and python3.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
POD=pod/counter-0

cat >"$WORK/counter.py" <<'E'
"""Count on the disk. A number is printed only once it is written there for good."""
import fcntl, os, signal, sys, time, uuid

data = sys.argv[1]
me, asked = uuid.uuid4().hex[:8], []
signal.signal(signal.SIGTERM, lambda *_: asked.append(time.time()))
# Each copy says that it lives, whether it may count or not.
alive = open(f"{data}/alive-{me}", "a", buffering=1)


def beat():
    alive.write(f"{time.time():.3f}\n")


lock = open(f"{data}/lock", "w")
while not asked:
    beat()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        print("another copy holds the lock", flush=True)
        time.sleep(0.1)

if not asked:
    journal = open(f"{data}/journal", "a+b", buffering=0)
    journal.seek(0)
    known = journal.read()
    # A line cut by a brutal stop was never printed.
    whole = known.rfind(b"\n") + 1
    journal.truncate(whole)
    lines = known[:whole].splitlines()
    n = int(lines[-1].split()[0]) if lines else 0
    while not asked:
        n += 1
        journal.write(f"{n} {me} {time.time():.3f}\n".encode())
        os.fsync(journal.fileno())
        print(n, flush=True)
        beat()
        time.sleep(0.1)

# Two seconds to finish what it does: a copy that is leaving still lives.
while asked and time.time() < asked[0] + 2:
    beat()
    time.sleep(0.1)
E

cat >"$WORK/woken.py" <<'E'
"""<old copy> <promised> <asked at>, the journal on stdin: another copy counts, from where, how fast.

Exit 1 while there is none, 2 when it started from less than what was promised."""
import sys

old, promised, since = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
lines = [line.split() for line in sys.stdin.read().splitlines()]
if not lines or lines[-1][1] == old:
    sys.exit(1)
first = next(line for line in lines if line[1] == lines[-1][1])
print(f"{first[0]} {float(first[2]) - since:.1f}")
sys.exit(2 if int(first[0]) <= promised else 0)
E

cat >"$WORK/verdict.py" <<'E'
"""<dir>: what the volume says. Exit 1 when a number is lost or two copies lived or counted."""
import itertools, pathlib, sys

data = pathlib.Path(sys.argv[1])
lines = [line.split() for line in (data / "journal").read_text().splitlines()]
numbers = [int(line[0]) for line in lines]
blocks = [writer for writer, _ in itertools.groupby(line[1] for line in lines)]
lives = []
for path in data.glob("alive-*"):
    beats = [float(b) for b in path.read_text().split()]
    if beats:
        lives.append((beats[0], beats[-1], path.name[6:]))
lives.sort()
both = [
    f"{a[2]} and {b[2]} for {min(a[1], b[1]) - b[0]:.1f}s"
    for a, b in itertools.combinations(lives, 2)
    if b[0] <= a[1]
]
lost = numbers != list(range(1, len(numbers) + 1))
two_writers = len(blocks) != len(set(blocks))
print(
    f"{len(numbers)} numbers, {'some lost or written twice' if lost else 'none lost'}; "
    f"{len(lives)} copies, {'alive together: ' + ', '.join(both) if both else 'never two alive'}; "
    f"{'two counted at once' if two_writers else 'never two counting'}"
)
sys.exit(bool(lost or both or two_writers))
E

cat >"$WORK/asked.py" <<'E'
"""What the containers of each namespace ask for, from a list of pods on stdin. The total comes last."""
import collections, json, sys

unit = {"m": 0.001, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}


def value(text):
    for suffix, factor in unit.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(text)


cpu, memory, pods, silent = (collections.Counter() for _ in range(4))
for pod in json.load(sys.stdin)["items"]:
    if pod["status"].get("phase") in ("Succeeded", "Failed"):
        continue
    for space in (pod["metadata"]["namespace"], "~total"):
        pods[space] += 1
        for box in pod["spec"]["containers"]:
            asks = box.get("resources", {}).get("requests", {})
            cpu[space] += value(asks.get("cpu", "0"))
            memory[space] += value(asks.get("memory", "0"))
            silent[space] += not asks
for space in sorted(pods):
    print(
        f"{space.lstrip('~')}: {pods[space]} pods, {cpu[space] * 1000:.0f}m cpu, "
        f"{memory[space] / 2**20:.0f} Mi, {silent[space]} containers that ask for nothing"
    )
E

asks() { # <when>: the total is left in $TOTAL
  kubectl get pods -A -o json | python3 "$WORK/asked.py" >"$WORK/asks"
  sed "s/^/$1: /" "$WORK/asks"
  TOTAL=$(tail -n 1 "$WORK/asks")
  note "$1: $TOTAL"
}
on_disk() { kubectl exec -n "$NS" "$POD" -- "$@"; }
last() { on_disk tail -n 1 /data/journal; }
counts() { [ "$(last | cut -d' ' -f1)" -gt 10 ]; }
absent() { ! kubectl get "$1" -n "$NS" >/dev/null 2>&1; }
settings() { on_disk sha256sum /settings/rules.json; }

# before: follow what it prints, thus promises, and know which copy counts.
before() {
  old=$(last | cut -d' ' -f2)
  timeout 120 kubectl logs -n "$NS" "$POD" -f --tail=5 >"$WORK/printed" 2>/dev/null &
  LOGS=$!
  sleep 5
}
now() { python3 -c 'import time; print(time.time())'; }
woken() {
  on_disk cat /data/journal >"$WORK/journal" || return 1
  python3 "$WORK/woken.py" "$old" "$promised" "$since" <"$WORK/journal" >"$WORK/woken" && return 0
  [ $? -eq 1 ] || { echo behind >"$WORK/behind"; return 0; }
  return 1
}
after() { # <what>, woken at $since
  local first took
  wait "$LOGS" 2>/dev/null || true
  promised=$(grep -E '^[0-9]+$' "$WORK/printed" | tail -n 1)
  until_ok 180 "$1: another copy counts" woken
  read -r first took <"$WORK/woken"
  [ ! -e "$WORK/behind" ] || fail "$1: $promised was promised, the next copy started from $first"
  [ "$(settings)" = "$SETTINGS" ] || fail "$1: the settings changed"
  WAKES="$WAKES $took"
  echo "$1: $promised was promised, the next copy started from $first, ${took}s after it was asked"
}
stop() { kubectl scale statefulset/counter -n "$NS" --replicas=0; }
wake() { since=$(now); kubectl scale statefulset/counter -n "$NS" --replicas=1; }
rested() { # <number>
  before; stop
  until_ok 60 "stop $1: the pod is gone" absent "$POD"
  sleep 10
  wake; after "stop $1, a rest, then a wake-up"
}
at_once() { # <number>
  before; stop; wake
  after "stop $1, woken while it stops"
}
verdict() { # <when> <pod>
  rm -rf "$WORK/data"; mkdir "$WORK/data"
  kubectl exec -n "$NS" "$2" -- tar c -C /data . | tar x -C "$WORK/data"
  if python3 "$WORK/verdict.py" "$WORK/data" >"$WORK/said"; then code=0; else code=1; fi
  note "$1: $(cat "$WORK/said")"
}
one_more() { # <pod> <claim>: the same program on a volume that exists
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: v1
kind: Pod
metadata: { name: $1 }
spec:
  terminationGracePeriodSeconds: 10
  containers:
    - name: counter
      image: python:3.12-alpine
      command: [python, /src/counter.py, /data]
      volumeMounts: [{ name: src, mountPath: /src }, { name: data, mountPath: /data }]
  volumes:
    - { name: src, configMap: { name: counter } }
    - { name: data, persistentVolumeClaim: { claimName: $2 } }
EOF
}
says() { grep -qE "$2" <<<"$(kubectl logs -n "$NS" "$1" --tail=200)"; }
why() { field "$1" '{.status.conditions[?(@.type=="PodScheduled")].message}'; }
refused() { grep -q ReadWriteOncePod <<<"$(why "$1")"; }

step "Cluster, with nothing on it"
create_cluster "$PRODUCT_DIR/tests/e2e/kind-config.yaml"
kubectl wait --for=condition=Available deployment --all -A --timeout=3m
kubectl version
asks "nothing on the cluster"
BARE=$TOTAL

step "A program that counts on a volume kept for one pod"
kubectl create configmap counter -n "$NS" --from-file="$WORK/counter.py"
kubectl create configmap settings -n "$NS" --from-literal=rules.json='{"allowed": ["read"]}'
kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: apps/v1
kind: StatefulSet
metadata: { name: counter }
spec:
  serviceName: counter
  replicas: 1
  selector: { matchLabels: { app: counter } }
  template:
    metadata: { labels: { app: counter } }
    spec:
      terminationGracePeriodSeconds: 10
      containers:
        - name: counter
          image: python:3.12-alpine
          command: [python, /src/counter.py, /data]
          resources: { requests: { cpu: 100m, memory: 128Mi } }
          volumeMounts:
            - { name: src, mountPath: /src }
            - { name: settings, mountPath: /settings, readOnly: true }
            - { name: data, mountPath: /data }
      volumes:
        - { name: src, configMap: { name: counter } }
        - { name: settings, configMap: { name: settings } }
  volumeClaimTemplates:
    - metadata: { name: data }
      spec: { accessModes: [ReadWriteOncePod], resources: { requests: { storage: 1Gi } } }
EOF
until_ok 180 "it counts" counts
asks "the program awake"
SETTINGS=$(settings)

step "Its settings refuse a write, its volume takes the same one"
if on_disk sh -c 'echo {} > /settings/rules.json' 2>"$WORK/err"; then fail "the settings were written"; fi
grep -i "read-only" "$WORK/err" || fail "refused for another reason: $(cat "$WORK/err")"
on_disk sh -c 'echo {} > /data/rules.json'

step "A second copy, tried while the first one lives"
one_more second data-counter-0
until_ok 60 "the second pod is refused" refused pod/second
sleep 20
[ "$(field pod/second '{.status.phase}')" = Pending ] || fail "the second pod started"
note "second pod refused: $(why pod/second)"
kubectl delete pod/second -n "$NS"

step "Ten stops and wake-ups"
WAKES=""
node=$(field "$POD" '{.spec.nodeName}')
rested 1; rested 2; rested 3
at_once 4; at_once 5; at_once 6

before
since=$(now)
docker exec "$node" pkill -9 -f /src/counter.py
after "stop 7, the process killed"

before
since=$(now)
kubectl delete "$POD" -n "$NS" --force --grace-period=0
after "stop 8, deleted by force, woken at once"

at_once 9; rested 10
note "seconds from each wake-up to the first number:$WAKES; the longest: $(tr ' ' '\n' <<<"$WAKES" | sort -n | tail -n 1)"
note "settings: same sha256 after each of the ten stops, a write in them refused"
verdict "ten stops" "$POD"
TEN=$code

step "At rest: what stays"
stop
until_ok 60 "the pod is gone" absent "$POD"
asks "the program asleep"
[ "$TOTAL" = "$BARE" ] || fail "asleep, the program still asks for something"
kubectl get pvc -n "$NS"

step "Now that the first one sleeps, the second pod is taken: it was refused for the volume"
one_more second data-counter-0
until_ok 60 "the second pod counts" says pod/second '^[0-9]+$'
kubectl delete pod/second -n "$NS"

# The trial must be able to fail: on an ordinary volume, both pods of one node enter.
step "Witness: two copies on a ReadWriteOnce volume"
kubectl apply -n "$NS" -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: shared }
spec: { accessModes: [ReadWriteOnce], resources: { requests: { storage: 1Gi } } }
EOF
one_more one shared
until_ok 90 "the first counts" says pod/one '^[0-9]+$'
one_more two shared
until_ok 90 "the second runs, held by the lock" says pod/two "holds the lock"
sleep 3
verdict "witness, ReadWriteOnce" pod/one
[ "$code" -eq 1 ] || fail "two copies lived and the verdict did not see them"
grep -q "never two counting" "$WORK/said" || fail "the lock let two copies count"
kubectl delete pod/one pod/two -n "$NS"

step "With what could wake it: KEDA $KEDA_VERSION and Elpio"
kubectl apply --server-side \
  -f "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml" >/dev/null
kubectl wait --for=condition=Available deployment --all -n keda --timeout=5m
load_product_images
helm install elpio "$PRODUCT_DIR/deploy/helm/elpio" -n elpio-system --create-namespace \
  --set webhook.enabled=false --wait --timeout 5m >/dev/null
asks "asleep, with KEDA and Elpio"

[ "$TEN" -eq 0 ] || fail "over the ten stops, a number was lost or two copies lived together"
kind delete cluster --name "$CLUSTER"
