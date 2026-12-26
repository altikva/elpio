#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-26
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The custom domain and external secret check on current add-ons.
set -euo pipefail
export KNATIVE_VERSION="${KNATIVE_VERSION:-v1.24.0}" KEDA_VERSION="${KEDA_VERSION:-2.21.2}"
export ESO_VERSION="${ESO_VERSION:-3.0.0}"
echo "Knative $KNATIVE_VERSION, KEDA $KEDA_VERSION"
exec bash "$(dirname "$0")/addons.sh"
