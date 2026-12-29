#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: lib.sh for the trials that start from the last published version.
# shellcheck shell=bash
set -euo pipefail

OLD=0.3.3

# Between two releases the code still has the version of the last one, and the upgrade would
# keep its image: try a copy of it with a version of its own.
product=$(cd "${PRODUCT_DIR:?set PRODUCT_DIR to the checkout of the code under test}" && pwd)
if grep -q "^version = \"$OLD\"" "$product/pyproject.toml"; then
  copy=$(mktemp -d)
  git -C "$product" archive HEAD | tar -x -C "$copy"
  sed -i.bak "s/^version = \"$OLD\"/version = \"0.3.99\"/" "$copy/pyproject.toml"
  sed -i.bak "s/\"$OLD\"/\"0.3.99\"/" "$copy/src/elpio/version.py"
  # The build of the image compares the packages it holds with the lock, this one included.
  sed -i.bak "/^name = \"elpio\"$/{n;s/\"$OLD\"/\"0.3.99\"/;}" "$copy/uv.lock"
  sed -i.bak -E "s/^(version|appVersion): \"?$OLD\"?/\1: \"0.3.99\"/" "$copy/deploy/helm/elpio/Chart.yaml"
  export PRODUCT_DIR="$copy"
fi
# shellcheck source=hack/checks/lib.sh
. "$(dirname "$0")/lib.sh"
[ "$VERSION" != "$OLD" ] || fail "the code under test still says $OLD"

# install_old [helm arguments...]: Elpio $OLD, from its chart and its published images.
install_old() {
  mkdir "$WORK/old"
  git -C "$product" archive "v$OLD" deploy | tar -x -C "$WORK/old"
  helm install elpio "$WORK/old/deploy/helm/elpio" -n elpio-system --create-namespace \
    --wait --timeout 5m "$@"
}
