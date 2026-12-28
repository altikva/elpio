#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A stateful program that keeps a count on its volume and acts on a
#              receiver outside of its pod, stopped and woken again and again.
#              Plain Kubernetes objects only.
#
# What must hold, written before the run:
#   1. Ten stops and wake-ups without a forced deletion (after a rest, during the
#      stop, process killed): never two copies alive, no number lost. One verdict
#      per stop, with the hours at which each copy lived.
#   2. A deletion forced without delay: two copies may live. Each launch has a
#      number that increases, given from outside of the program, and the receiver
#      checks it. Once the new copy is known to it, no act of the old one succeeds.
#      The old one must live well over two seconds after that, and keep trying.
#   3. Witness: when the receiver does not check the number, the old copy succeeds.
#   4. The receiver is killed and started again in the middle: it still refuses the
#      old number, for an act and for a launch, and still takes the acts of the new one.
# A guard that never had to serve is not proven: that is a failure too.
#
# To make the old copy live long, its node loses its kubelet before the deletion: the
# cluster can no longer stop anything there. The same deletion is also played on a
# healthy node, where the time that both live is measured and not asked for.
#
# Not tried: the loss of a machine, a volume that moves to another one. An act that the
# receiver took just before the new launch stays done.
#
#   PRODUCT_DIR=. hack/checks/sleeping-pod.sh
#
# Needs docker, kind, kubectl and python3.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

cat >"$WORK/counter.py" <<'E'
"""<receiver url> lock|no-lock <seconds>: count on the disk and act on the receiver.

A number is printed only once it is written on the disk for good. Asked to stop, the
program goes on for some seconds, as one that ends its work. It ignores refusals and
tries again: the guard is not here. $LAUNCH is the number of its launch."""
import fcntl, os, signal, sys, time, urllib.error, urllib.request, uuid

receiver, guard, finish = sys.argv[1], sys.argv[2], float(sys.argv[3])
data, launch = os.environ.get("DATA", "/data"), os.environ["LAUNCH"]
me, asked = uuid.uuid4().hex[:8], []
signal.signal(signal.SIGTERM, lambda *_: asked.append(time.time()))
# Each copy says that it lives, whether it may act or not.
alive = open(f"{data}/alive-{me}", "a", buffering=1)


def beat():
    alive.write(f"{time.time():.3f}\n")


def done():
    return asked and time.time() >= asked[0] + finish


def send(what, *more):
    path = "/".join([receiver, what, me, launch, *map(str, more)])
    try:
        urllib.request.urlopen(urllib.request.Request(path, method="POST"), timeout=2).close()
        return True
    except urllib.error.HTTPError as refusal:
        print(what, "refused", refusal.code, flush=True)
    except OSError as error:
        print(what, "not sent", error, flush=True)
    return False


# Never given back: the kernel frees it when the process is dead.
lock = open(f"{data}/lock", "w")
while guard == "lock" and not done():
    beat()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        print("another copy holds the lock", flush=True)
        time.sleep(0.1)
while not done():
    beat()
    if send("launch"):
        break
    time.sleep(0.2)
if done():
    sys.exit()

journal = open(f"{data}/journal", "a+b", buffering=0)
journal.seek(0)
known = journal.read()
# A line cut by a brutal stop was never printed.
whole = known.rfind(b"\n") + 1
journal.truncate(whole)
lines = known[:whole].splitlines()
n = int(lines[-1].split()[0]) if lines else 0
while not done():
    n += 1
    journal.write(f"{n} {me} {time.time():.3f}\n".encode())
    os.fsync(journal.fileno())
    print(n, flush=True)
    beat()
    send("act", n)
    time.sleep(0.1)
E

cat >"$WORK/receiver.py" <<'E'
"""POST /<scope>/launch/<who>/<number> makes a copy known, POST /<scope>/act/<who>/<number>/<n>
acts. GET /<scope> lists both in the order of arrival. One request at a time, so one order.

A launch must have a higher number than the last one. An act must have the last number,
except in the scope "unchecked". What it knows is on the disk before it answers."""
import collections, http.server, os, time

store = os.environ.get("STORE", "/store") + "/records"
rows = []
if os.path.exists(store):
    with open(store) as before:
        rows = [line.split() for line in before.read().splitlines()]
last = collections.Counter()
for scope, _, what, _, number, said in rows:
    if what == "launch" and said == "accepted":
        last[scope] = int(number)
disk = open(store, "a", buffering=1)


def record(*row):
    rows.append([str(cell) for cell in row])
    disk.write(" ".join(rows[-1]) + "\n")
    os.fsync(disk.fileno())


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 2

    def do_POST(self):
        scope, what, who, number, *_ = self.path.strip("/").split("/")
        number = int(number)
        if what == "launch":
            good = number > last[scope]
        else:
            good = number == last[scope] or scope == "unchecked"
        record(scope, f"{time.time():.3f}", what, who, number, "accepted" if good else "refused")
        if good and what == "launch":
            last[scope] = number
        self.answer(200 if good else 409, "")

    def do_GET(self):
        scope = self.path.strip("/")
        self.answer(200, "".join(" ".join(row[1:]) + "\n" for row in rows if row[0] in (scope, "*")))

    def answer(self, code, text):
        self.send_response(code)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *_):
        pass


record("*", f"{time.time():.3f}", "start", "-", 0, "accepted")
http.server.HTTPServer(("", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
E

cat >"$WORK/crossing.py" <<'E'
"""<records> <old copy> <new copy> [<dir of the volume>]: how the two met.

The hours come from what each copy wrote on the volume, or without it from what the receiver
saw of them. Then, on the last line, for the script: <1 when they lived together> <acts of the old one
accepted once the new one is known> <refused> <seconds between that and its last try>
<refused after the receiver started again> <acts of the new one accepted after that>."""
import datetime, pathlib, sys

records, old, new, *data = sys.argv[1:]
rows = [line.split() for line in pathlib.Path(records).read_text().splitlines()]


def clock(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-4]


def life(who):
    if data:
        beats = [float(b) for b in (pathlib.Path(data[0]) / f"alive-{who}").read_text().split()]
    else:
        beats = [float(row[0]) for row in rows if row[2] == who]
    return beats[0], beats[-1]


def acts(who, among):
    return [row for row in among if row[1] == "act" and row[2] == who]


known = next(i for i, row in enumerate(rows) if row[1:3] == ["launch", new] and row[4] == "accepted")
if not acts(old, rows[:known]) or not acts(new, rows[known:]):
    sys.exit(f"a copy never acted: {old} or {new}")
(born, dead), (woken, _) = life(old), life(new)
together = max(0.0, dead - woken)
late = acts(old, rows[known:])
accepted = sum(row[4] == "accepted" for row in late)
since = float(rows[known][0])
starts = [i for i, row in enumerate(rows) if row[1] == "start" and i > known]
again = acts(old, rows[starts[-1]:]) if starts else []
print(
    f"old {old} (launch {acts(old, rows)[0][3]}) alive {clock(born)} to {clock(dead)}, "
    f"new {new} (launch {rows[known][3]}) from {clock(woken)}: "
    f"{f'TOGETHER {together:.1f}s' if together else f'apart, {woken - dead:.1f}s between them'}; "
    f"new one known at {clock(since)}, then from the old one {accepted} acts accepted, {len(late) - accepted} refused"
    + (f", {len(again)} of them tried after the receiver started again at {clock(float(rows[starts[-1]][0]))}" if starts else "")
)
tried = float(late[-1][0]) - since if late else 0
refused_again = sum(row[4] == "refused" for row in again)
goes_on = sum(row[4] == "accepted" for row in acts(new, rows[starts[-1]:])) if starts else 0
print(int(together > 0), accepted, len(late) - accepted, int(tried), refused_again, goes_on)
E

cat >"$WORK/woken.py" <<'E'
"""<new copy> <promised> <asked at>, the journal on stdin: from where the new copy counts, how fast.

Exit 1 when it does not, or started from less than what was promised."""
import sys

new, promised, since = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
first = next(line for line in map(str.split, sys.stdin.read().splitlines()) if line[1] == new)
print(f"{first[0]} {float(first[2]) - since:.1f}")
sys.exit(int(first[0]) <= promised)
E

cat >"$WORK/journal.py" <<'E'
"""<records> <dir of the volume>: nothing lost, one writer at a time, no copy unseen."""
import itertools, pathlib, sys

data = pathlib.Path(sys.argv[2])
lines = [line.split() for line in (data / "journal").read_text().splitlines()]
numbers = [int(line[0]) for line in lines]
writers = [writer for writer, _ in itertools.groupby(line[1] for line in lines)]
rows = [line.split() for line in pathlib.Path(sys.argv[1]).read_text().splitlines()]
launched = sorted(row[2] for row in rows if row[1] == "launch" and row[4] == "accepted")
lived = sorted(path.name[6:] for path in data.glob("alive-*"))
lost = numbers != list(range(1, len(numbers) + 1))
print(
    f"{len(numbers)} numbers, {'SOME LOST or written twice' if lost else 'none lost'}; {len(lived)} copies "
    f"lived, {len(launched)} known to the receiver, {len(writers)} turns of writing"
)
sys.exit(bool(lost or len(writers) != len(set(writers)) or launched != lived))
E

cat >"$WORK/asked.py" <<'E'
"""What the containers ask for, from a list of pods on stdin."""
import json, sys

unit = {"m": 0.001, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}


def value(text):
    for suffix, factor in unit.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(text)


pods = [p for p in json.load(sys.stdin)["items"] if p["status"].get("phase") not in ("Succeeded", "Failed")]
asks = [box.get("resources", {}).get("requests", {}) for pod in pods for box in pod["spec"]["containers"]]
print(
    f"{len(pods)} pods, {sum(value(a.get('cpu', '0')) for a in asks) * 1000:.0f}m cpu, "
    f"{sum(value(a.get('memory', '0')) for a in asks) / 2**20:.0f} Mi, {asks.count({})} containers that ask for nothing"
)
E

WRONG=0
wrong() { echo "::error::$*"; WRONG=$((WRONG + 1)); }
asks() { # <when>: also left in $TOTAL
  TOTAL=$(kubectl get pods -A -o json | python3 "$WORK/asked.py")
  note "$1: $TOTAL"
}
now() { python3 -c 'import time; print(time.time())'; }
absent() { ! kubectl get "$1" -n "$NS" >/dev/null 2>&1; }

# One program at a time: $NAME is its StatefulSet, and its scope on the receiver.
pod() { echo "pod/$NAME-0"; }
on_disk() { kubectl exec -n "$NS" "$(pod)" -- "$@"; }
settings() { on_disk sha256sum /settings/rules.json; }
records() { kubectl exec -n "$NS" receiver -- wget -qO- "http://127.0.0.1:8080/$NAME" >"$WORK/records"; }
last_launch() { records && awk '$2 == "launch" && $5 == "accepted" { who = $3 } END { print who }' "$WORK/records"; }
acts() { [ "$(awk -v who="$1" '$2 == "act" && $3 == who' "$WORK/records" | wc -l)" -gt 10 ]; }
is_acting() { new=$(last_launch) && [ -n "$new" ] && acts "$new"; }
another() { is_acting && [ "$new" != "$old" ]; }

# The number of the next launch, set before the pod is made. The kubelet may take a
# moment to see it: a copy that starts with the old number would be refused.
number() {
  LAUNCH=$((LAUNCH + 1))
  kubectl create configmap launch -n "$NS" --from-literal=number="$LAUNCH" --dry-run=client -o yaml |
    kubectl apply -n "$NS" -f - >/dev/null
  sleep 2
}
LAUNCH=0

program() { # <name> <lock|no-lock> <seconds it goes on once asked to stop> <claim|scratch>
  local claim="" scratch=""
  NAME=$1
  if [ "$4" = claim ]; then
    claim="volumeClaimTemplates: [{ metadata: { name: data }, spec: { accessModes: [ReadWriteOncePod], resources: { requests: { storage: 1Gi } } } }]"
  else
    scratch="- { name: data, emptyDir: {} }"
  fi
  number
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: apps/v1
kind: StatefulSet
metadata: { name: $1 }
spec:
  serviceName: $1
  replicas: 1
  selector: { matchLabels: { app: $1 } }
  template:
    metadata: { labels: { app: $1 } }
    spec:
      terminationGracePeriodSeconds: $(($3 + 10))
      containers:
        - name: counter
          image: python:3.12-alpine
          command: [python, /src/counter.py, "http://receiver/$1", $2, "$3"]
          env: [{ name: LAUNCH, valueFrom: { configMapKeyRef: { name: launch, key: number } } }]
          resources: { requests: { cpu: 100m, memory: 128Mi } }
          volumeMounts:
            - { name: src, mountPath: /src }
            - { name: settings, mountPath: /settings, readOnly: true }
            - { name: data, mountPath: /data }
      volumes:
        - { name: src, configMap: { name: programs } }
        - { name: settings, configMap: { name: settings } }
        $scratch
  $claim
EOF
  until_ok 180 "$1: it acts" is_acting
}
stop() { kubectl scale "statefulset/$NAME" -n "$NS" --replicas=0; }
wake() { since=$(now); kubectl scale "statefulset/$NAME" -n "$NS" --replicas=1; }
machine() { field "$(pod)" '{.spec.nodeName}'; }
end_processes() { # <node>: what still runs of the program there
  docker exec "$1" pkill -9 -f /src/counter.py || echo "$1: nothing left to stop"
}

met() { # <what> <volume|receiver>: how the two copies met
  records
  if [ "$2" = volume ]; then
    rm -rf "$WORK/data"; mkdir "$WORK/data"
    on_disk tar c -C /data . | tar x -C "$WORK/data"
    python3 "$WORK/crossing.py" "$WORK/records" "$old" "$new" "$WORK/data" >"$WORK/met"
  else
    python3 "$WORK/crossing.py" "$WORK/records" "$old" "$new" >"$WORK/met"
  fi
  said="$1: $(head -n 1 "$WORK/met")"
  read -r together accepted refused tried again goes_on < <(tail -n 1 "$WORK/met")
  echo "$said"
}

ordinary() { # <number> <how>
  local promised first took
  old=$(last_launch)
  timeout 120 kubectl logs -n "$NS" "$(pod)" -f --tail=5 >"$WORK/printed" 2>/dev/null &
  LOGS=$!
  sleep 5
  number
  case "$2" in
    rest) stop; until_ok 60 "stop $1: the pod is gone" absent "$(pod)"; sleep 10; wake ;;
    at-once) stop; wake ;;
    killed) since=$(now); docker exec "$(machine)" pkill -9 -f /src/counter.py ;;
  esac
  until_ok 180 "stop $1, $2: another copy acts" another
  wait "$LOGS" 2>/dev/null || true
  met "stop $1, $2" volume
  [ "$together" -eq 0 ] || wrong "stop $1, $2: two copies lived together"
  [ "$accepted" -eq 0 ] || wrong "stop $1, $2: the old copy acted after the new one was known"
  promised=$(grep -E '^[0-9]+$' "$WORK/printed" | tail -n 1)
  python3 "$WORK/woken.py" "$new" "$promised" "$since" <"$WORK/data/journal" >"$WORK/woken" ||
    wrong "stop $1, $2: $promised was promised, the next copy started from $(cat "$WORK/woken")"
  read -r first took <"$WORK/woken"
  [ "$(settings)" = "$SETTINGS" ] || wrong "stop $1, $2: the settings changed"
  echo "stop $1, $2: $promised was promised, the next copy started from $first, ${took}s after it was asked"
  STOPS=$((STOPS + 1))
}

force() { kubectl delete "$(pod)" -n "$NS" --force --grace-period=0; }
restart_receiver() {
  docker exec "$CLUSTER-control-plane" pkill -9 -f /src/receiver.py
  until_ok 60 "the receiver started again" started_again
}
started_again() { records && [ "$(awk '$2 == "start"' "$WORK/records" | wc -l)" -gt "$STARTS" ]; }

# on_a_silent_node <name>: the old copy goes on, on a node that the cluster no longer reaches.
on_a_silent_node() {
  local node other
  program "$1" no-lock 120 scratch
  old=$new
  node=$(machine)
  number
  kubectl cordon "$node"
  docker exec "$node" systemctl stop kubelet
  force
  until_ok 180 "$1: another copy acts" another
  sleep 10
  records
  STARTS=$(awk '$2 == "start"' "$WORK/records" | wc -l)
  restart_receiver
  if kubectl exec -n "$NS" receiver -- python -c \
    "import urllib.request as r; r.urlopen(r.Request('http://127.0.0.1:8080/$1/launch/again/$((LAUNCH - 1))', method='POST'))"; then RELAUNCH=accepted; else RELAUNCH=refused; fi
  sleep 10
  met "forced, silent node, $1" receiver
  grep -q " launch again $((LAUNCH - 1)) $RELAUNCH" "$WORK/records" || fail "$1: the second launch did not reach the receiver"
  note "$said"
  other=$(machine)
  [ "$other" != "$node" ] || wrong "$1: the new copy is on the same node"
  end_processes "$node"
  docker exec "$node" systemctl start kubelet
  kubectl uncordon "$node"
  stop
  end_processes "$other"
  until_ok 90 "$1: the pod is gone" absent "$(pod)"
  kubectl wait "node/$node" --for=condition=Ready --timeout=2m
}

one_more() { # the same program on the volume of the first one
  number
  kubectl apply -n "$NS" -f - <<EOF
apiVersion: v1
kind: Pod
metadata: { name: second }
spec:
  terminationGracePeriodSeconds: 5
  containers:
    - name: counter
      image: python:3.12-alpine
      command: [python, /src/counter.py, "http://receiver/second", lock, "1"]
      env: [{ name: LAUNCH, valueFrom: { configMapKeyRef: { name: launch, key: number } } }]
      volumeMounts: [{ name: src, mountPath: /src }, { name: data, mountPath: /data }]
  volumes:
    - { name: src, configMap: { name: programs } }
    - { name: data, persistentVolumeClaim: { claimName: data-$NAME-0 } }
EOF
}
says() { grep -qE "$2" <<<"$(kubectl logs -n "$NS" "$1" --tail=200)"; }
why() { field "$1" '{.status.conditions[?(@.type=="PodScheduled")].message}'; }
kept_out() { grep -q ReadWriteOncePod <<<"$(why "$1")"; }

step "Cluster of two workers, and the receiver on the control plane"
cat >"$WORK/kind.yaml" <<'EOF'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes: [{ role: control-plane }, { role: worker }, { role: worker }]
EOF
create_cluster "$WORK/kind.yaml"
kubectl version
kubectl create configmap programs -n "$NS" --from-file="$WORK/counter.py" --from-file="$WORK/receiver.py"
kubectl create configmap settings -n "$NS" --from-literal=rules.json='{"allowed": ["read"]}'
kubectl apply -n "$NS" -f - <<EOF
apiVersion: v1
kind: Pod
metadata: { name: receiver, labels: { app: receiver } }
spec:
  nodeName: $CLUSTER-control-plane
  containers:
    - name: receiver
      image: python:3.12-alpine
      command: [python, /src/receiver.py]
      readinessProbe: { tcpSocket: { port: 8080 }, periodSeconds: 1 }
      volumeMounts: [{ name: src, mountPath: /src }, { name: store, mountPath: /store }]
  volumes: [{ name: src, configMap: { name: programs } }, { name: store, emptyDir: {} }]
---
apiVersion: v1
kind: Service
metadata: { name: receiver }
spec: { selector: { app: receiver }, ports: [{ port: 80, targetPort: 8080 }] }
EOF
kubectl wait pod/receiver -n "$NS" --for=condition=Ready --timeout=3m
kubectl wait --for=condition=Available deployment --all -A --timeout=3m
asks "before the program"
BARE=$TOTAL

step "The program, on a volume kept for one pod"
program steady lock 5 claim
SETTINGS=$(settings)
if on_disk sh -c 'echo {} > /settings/rules.json' 2>"$WORK/err"; then fail "the settings were written"; fi
grep -i "read-only" "$WORK/err" || fail "refused for another reason: $(cat "$WORK/err")"
on_disk sh -c 'echo {} > /data/rules.json'

step "A second pod, tried while the first one lives"
one_more
until_ok 60 "the second pod is kept out, for the volume" kept_out pod/second
sleep 20
[ "$(field pod/second '{.status.phase}')" = Pending ] || fail "the second pod started"
kubectl delete pod/second -n "$NS"

step "1. Ten stops without a forced deletion"
STOPS=0
ordinary 1 rest; ordinary 2 at-once; ordinary 3 killed; ordinary 4 rest; ordinary 5 at-once
ordinary 6 rest; ordinary 7 at-once; ordinary 8 killed; ordinary 9 rest; ordinary 10 at-once
if python3 "$WORK/journal.py" "$WORK/records" "$WORK/data" >"$WORK/said"; then :; else
  wrong "over the ten stops: $(cat "$WORK/said")"
fi
note "$STOPS stops without a forced deletion: $(cat "$WORK/said"); points that do not hold: $WRONG"

step "Asleep, it asks for nothing, and its volume takes the second pod"
stop
until_ok 60 "the pod is gone" absent "$(pod)"
asks "the program asleep"
[ "$TOTAL" = "$BARE" ] || wrong "asleep, the program still asks for something"
one_more
until_ok 60 "the second pod counts" says pod/second '^[0-9]+$'
kubectl delete pod/second -n "$NS"

step "2a. A forced deletion on a healthy node"
program healthy no-lock 30 claim
old=$new
number; force
until_ok 180 "healthy: another copy acts" another
sleep 10
met "forced, healthy node" volume
note "$said"
[ "$accepted" -eq 0 ] || wrong "healthy node: the old copy acted after the new one was known"
stop
end_processes "$(machine)"
until_ok 90 "healthy: the pod is gone" absent "$(pod)"

step "2b and 4. A forced deletion on a silent node, then the receiver starts again"
on_a_silent_node checked
[ "$accepted" -eq 0 ] || wrong "checked: the old copy acted after the new one was known"
[ "$refused" -gt 0 ] || wrong "checked: the old copy tried nothing, the number is not proven"
[ "$tried" -ge 10 ] || wrong "checked: the old copy tried for ${tried}s only"
[ "$again" -gt 0 ] || wrong "checked: the old copy tried nothing once the receiver was back"
[ "$goes_on" -gt 0 ] || wrong "checked: the receiver no longer takes the acts of the new copy"
[ "$RELAUNCH" = refused ] || wrong "checked: the receiver took a launch with the old number"

step "3. Witness: the number is not checked"
on_a_silent_node unchecked
[ "$accepted" -gt 0 ] || wrong "unchecked: the old copy did not succeed, the trial cannot fail"

step "Verdict"
[ "$WRONG" -eq 0 ] || fail "$WRONG points do not hold"
note "all points hold"
kind delete cluster --name "$CLUSTER"
