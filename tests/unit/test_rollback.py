# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the choice of a revision and the rollback command.

import json
import shlex

import pytest
from click.testing import CliRunner

from elpio.cli import main
from elpio.models.service import ElpioServiceSpec
from elpio.rollback import CannotRollBack, choose, moved, pin, replaced


def _revision(number, ready=True):
    return {
        "metadata": {
            "name": f"api-{number:05d}",
            "labels": {"serving.knative.dev/configurationGeneration": str(number)},
        },
        # A revision at zero is still Ready, and not Active.
        "status": {
            "conditions": [
                {"type": "Active", "status": "False"},
                {"type": "Ready", "status": "True" if ready else "False"},
            ]
        },
    }


def _service(*traffic, created="api-00010", asked=None, generation=2):
    """A Knative Service that serves ``traffic``, as ``asked`` unless said otherwise."""
    return {
        "metadata": {"generation": generation},
        "spec": {"traffic": list(traffic) if asked is None else asked},
        "status": {
            "observedGeneration": 2,
            "traffic": list(traffic),
            "latestCreatedRevisionName": created,
        },
    }


def _to(number, percent=100, **more):
    return {"revisionName": f"api-{number:05d}", "percent": percent, **more}


# Nine and ten: the order is that of the numbers, not of the names or of the list.
REVISIONS = [_revision(10), _revision(8, ready=False), _revision(9), _revision(7)]


@pytest.mark.parametrize(
    ("traffic", "expected"),
    [
        ([_to(10, latestRevision=True)], "api-00009"),
        ([_to(9)], "api-00007"),  # a second rollback, over one that never was ready
        ([_to(9, 80), _to(10, 20, latestRevision=True)], "api-00009"),  # the end of a trial
        ([_to(10, latestRevision=True), _to(7, 0, tag="old")], "api-00009"),
    ],
)
def test_goes_to_the_ready_revision_before(traffic, expected):
    assert choose(_service(*traffic), REVISIONS) == expected


def test_a_change_that_never_was_ready_keeps_the_version_that_serves():
    service = _service(_to(10, latestRevision=True), created="api-00011")
    assert choose(service, [*REVISIONS, _revision(11, ready=False)]) == "api-00010"


def test_named_revision():
    assert choose(_service(_to(10)), REVISIONS, "api-00007") == "api-00007"
    with pytest.raises(CannotRollBack, match="api-00007, api-00009, api-00010"):
        choose(_service(_to(10)), REVISIONS, "api-00008")


@pytest.mark.parametrize("traffic", [[_to(7)], []])
def test_nothing_to_go_to(traffic):
    with pytest.raises(CannotRollBack):
        choose(_service(*traffic), REVISIONS)


def test_pin_keeps_the_tagged_addresses_and_is_a_valid_spec():
    before = [{"latestRevision": True, "percent": 90}, {**_to(9, 10), "tag": "next"}]
    for revision in ("api-00007", None):
        after = pin(before, revision)
        ElpioServiceSpec.model_validate({"image": "x:1", "traffic": after})
        assert after[1:] == [{**_to(9, 0), "tag": "next"}]
    assert pin([_to(9)], None) is None


def test_moved():
    assert moved(_service(_to(9), _to(10, 0, tag="next")), "api-00009")
    assert not moved(_service(_to(9, 50), _to(10, 50)), "api-00009")
    assert not moved(_service(), "api-00009")
    assert moved(_service(_to(10, latestRevision=True)), None)
    assert not moved(_service(_to(9)), None)
    # Knative follows the latest when nothing is asked.
    assert moved(_service(_to(10, latestRevision=True), asked=[]), None)


def test_moved_waits_until_the_setting_is_read():
    # Revision 10 serves already, as the latest: it is not pinned yet.
    latest = _to(10, latestRevision=True)
    assert not moved(_service(latest, asked=[]), "api-00010")
    assert not moved(_service(latest, asked=[{"latestRevision": True, "percent": 100}]), "api-00010")
    assert not moved(_service(latest, asked=[_to(10)], generation=3), "api-00010")
    assert moved(_service(_to(10), asked=[_to(10)]), "api-00010")


def test_replaced_is_for_a_split_only():
    split = [_to(9, 90), {"latestRevision": True, "percent": 10}]
    assert replaced(split) == split
    for traffic in (None, [_to(9)], [_to(9), _to(10, 0, tag="next")]):
        assert replaced(traffic) is None


@pytest.fixture
def cluster(monkeypatch):
    """What kubectl answers; ``patches`` has what the command wrote."""

    class Cluster:
        engine = "knative"
        follows = True
        traffic = [_to(10, latestRevision=True)]
        asked = None  # what the ElpioService sets
        patches = []

        def run(self, argv, **_):
            out = {}
            if argv[1] == "patch":
                wanted = json.loads(argv[argv.index("-p") + 1])["spec"]["traffic"]
                self.patches = [*self.patches, wanted]
                if self.follows:
                    self.traffic = wanted or [_to(10, latestRevision=True)]
            elif argv[2] == "elpioservice.elpio.io":
                out = {"spec": {"traffic": self.asked}, "status": {"engine": self.engine} if self.engine else {}}
            elif argv[2] == "revisions.serving.knative.dev":
                out = {"items": REVISIONS}
            else:
                out = _service(*self.traffic)
            return type("Done", (), {"returncode": 0, "stdout": json.dumps(out)})()

    made = Cluster()
    monkeypatch.setattr("elpio.cli.subprocess.run", made.run)
    monkeypatch.setattr("elpio.cli.time.sleep", lambda _: None)
    return made


def test_command_moves_the_traffic_and_says_what_comes_next(cluster):
    res = CliRunner().invoke(main, ["rollback", "api", "-n", "demo"])
    assert res.exit_code == 0, res.output
    assert cluster.patches == [[_to(9)]]
    assert "api-00009" in res.stdout
    assert "elpio rollback api -n demo --to-latest" in res.stdout


def test_command_follows_the_latest_again(cluster):
    cluster.traffic = [_to(9)]
    res = CliRunner().invoke(main, ["rollback", "api", "--to-latest"])
    assert res.exit_code == 0, res.output
    assert cluster.patches == [None]


@pytest.mark.parametrize(
    ("engine", "said"), [("keda", "keeps no previous revision"), (None, "not handled")]
)
def test_command_refuses_without_a_change(cluster, engine, said):
    cluster.engine = engine
    res = CliRunner().invoke(main, ["rollback", "api"])
    assert res.exit_code == 1
    assert said in res.stderr and "Nothing was changed" in res.stderr
    assert cluster.patches == []


def test_command_fails_when_the_traffic_does_not_move(cluster):
    cluster.follows = False
    res = CliRunner().invoke(main, ["rollback", "api", "--timeout", "0"])
    assert res.exit_code == 1
    assert "does not after 0 seconds" in res.stderr


def test_command_refuses_two_targets(cluster):
    res = CliRunner().invoke(main, ["rollback", "api", "--to", "api-00007", "--to-latest"])
    assert res.exit_code == 2
    assert cluster.patches == []


@pytest.mark.parametrize("option", [[], ["--to-latest"]])
def test_command_shows_how_to_put_a_split_back(cluster, option):
    cluster.asked = [_to(9, 90), {"latestRevision": True, "percent": 10, "tag": "next"}]
    cluster.traffic = [_to(9, 90), _to(10, 10, latestRevision=True, tag="next")]
    res = CliRunner().invoke(main, ["rollback", "api", "-n", "demo", *option])
    assert res.exit_code == 0, res.output
    (line,) = [x for x in res.stdout.splitlines() if x.startswith("kubectl patch")]
    argv = shlex.split(line)
    assert argv[2:6] == ["elpioservice", "api", "-n", "demo"]
    assert json.loads(argv[argv.index("-p") + 1]) == {"spec": {"traffic": cluster.asked}}


def test_command_says_nothing_of_a_split_without_one(cluster):
    res = CliRunner().invoke(main, ["rollback", "api"])
    assert "split" not in res.stdout
