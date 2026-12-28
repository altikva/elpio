# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the Helm chart, read as text (no helm needed).

from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).parents[2] / "deploy" / "helm" / "elpio"
# The sections that every published chart has.
FIRST = {"engine", "image", "operator", "webhook", "functions", "api", "rbac", "serviceAccount"}
ADDED = sorted(set(yaml.safe_load((CHART / "values.yaml").read_text())) - FIRST)


@pytest.mark.parametrize("section", ADDED)
def test_a_section_added_later_may_be_missing(section):
    """`helm upgrade --reuse-values` gives the new templates the values of the previous chart:
    `.Values.<section>.<key>` then stops the upgrade, where `(.Values.<section>).<key>` is empty."""
    for template in sorted((CHART / "templates").iterdir()):
        text = template.read_text()
        if text.startswith("{{- if (.Values.%s)." % section):
            continue  # the whole file is left out
        assert f".Values.{section}." not in text, template.name
