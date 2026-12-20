"""The enums behind the IR, decisions and records have the values that keys and `.zest/` records specify."""

import json
import struct
from enum import Enum
from pathlib import Path

import pytest

from zest.core import decide, ir, keys
from zest.exec import protocol, scheduler
from zest.frontend import types, values
from zest.state import entries, facts, history, layout, logs, manifests


def _members(enum: type[Enum]) -> dict[str, object]:
    return {m.name: m.value for m in enum}


def test_ir_enums_keep_their_numbers():
    assert _members(ir.Kind) == {"TASK": 0, "SOURCE": 1}
    assert _members(ir.Flag) == {"CACHED": 1, "ALWAYS": 2, "INTERACTIVE": 4, "TEST": 8, "HIDDEN": 16, "REQUIRED": 32}
    assert _members(ir.Role) == {"VALUE": 0, "NEEDS": 1, "OUT": 2, "SCRATCH": 3, "ARGS": 4, "INTERACTIVE": 5}
    assert _members(ir.EachKind) == {"LIST": 0, "CALLBACK": 1, "TASK": 2}
    assert _members(ir.WriteKind) == {"OUT": 0, "CREATES": 1, "MODIFIES": 2}


def test_flags_combine_as_a_bit_set():
    assert int(ir.Flag.CACHED | ir.Flag.ALWAYS) == 3
    assert ir.Flag(5) == ir.Flag.CACHED | ir.Flag.INTERACTIVE


def test_decision_and_location_words_are_plain_strings():
    assert _members(decide.Outcome) == {
        "EVALUATE": "evaluate",
        "UP_TO_DATE": "up-to-date",
        "RESTORE": "restore",
        "RUN": "run",
        "UNKNOWN": "unknown",
    }
    assert _members(decide.Phase) == {"PLAN": "plan", "EXECUTE": "execute"}
    states = {"HOLDS": "holds", "BEING_WRITTEN": "being-written", "OTHER": "other", "MISSING": "missing"}
    assert _members(decide.LocationState) == states
    assert _members(facts.LocationState) == states
    assert f"{decide.Outcome.UP_TO_DATE}" == "up-to-date"


def test_envelope_statuses_and_run_statuses_keep_their_values():
    assert _members(protocol.Status) == {"OK": 0, "FAILED": 1, "CANCELLED": 2, "NOT_STORED": 3}
    assert _members(scheduler.RunStatus) == {
        "PENDING": "pending",
        "RUNNING": "running",
        "DONE": "done",
        "FAILED": "failed",
        "NOT_RUN": "not run",
    }


def test_change_kinds_and_value_origins_keep_their_words():
    assert _members(keys.ChangeKind) == {"ADDED": "added", "REMOVED": "removed", "CHANGED": "changed"}
    assert _members(values.Origin) == {
        "COMMAND_LINE": "command line",
        "DEFAULT": "default",
        "BOUND": "bind",
        "LINKED": "link",
        "REQUIRED": "required",
    }
    assert _members(types.ParameterKind) == {"POSITIONAL": "positional", "KEYWORD": "keyword", "VARARGS": "varargs"}


def test_a_changed_component_reports_its_kind_as_text():
    (change,) = keys.diff({"a": b"1"}, {})
    assert change.kind == "removed"


def test_log_records_keep_their_tag_bytes(tmp_path):
    assert _members(logs.LogKind) == {
        "STDOUT": b"o",
        "STDERR": b"e",
        "QUIET_STDOUT": b"q",
        "QUIET_STDERR": b"r",
        "WARNING": b"w",
    }
    path = tmp_path / "live.log"
    writer = logs.LogWriter(str(path))
    writer.write(logs.LogKind.STDERR, b"hi")
    writer.close()
    raw = path.read_bytes()
    assert raw[:1] == b"e"
    assert raw[logs.HEADER.size :] == b"hi"
    assert struct.unpack_from(">cdI", raw)[2] == 2
    assert logs.read_all(str(path))[0].kind == b"e"


def test_a_manifest_is_written_with_the_state_and_kind_words(tmp_path):
    root = layout.create_root(str(tmp_path / "project"))
    out = tmp_path / "out"
    out.mkdir()
    (out / "f.txt").write_text("x")
    (out / "d").mkdir()
    (out / "l").symlink_to("f.txt")
    manifests.begin(root, str(out), "run")
    raw = json.loads(Path(manifests.path_of(root, str(out))).read_bytes())
    assert raw["state"] == "being-written"
    manifests.finish(root, str(out), "run")
    raw = json.loads(Path(manifests.path_of(root, str(out))).read_bytes())
    assert raw["state"] == "written"
    assert {rel: item[0] for rel, item in raw["files"].items()} == {"": "dir", "f.txt": "file", "d": "dir", "l": "link"}
    read = manifests.read(root, str(out))
    assert read is not None and read.state is manifests.ManifestState.WRITTEN


def test_an_entry_records_file_kinds_as_words(tmp_path):
    root = layout.create_root(str(tmp_path / "project"))
    source = tmp_path / "a.txt"
    source.write_text("data")
    new = entries.NewEntry(
        task="t",
        task_id="id",
        key="k1",
        values=(),
        result=b"r",
        duration=0.0,
        started=0.0,
        log=None,
        listings=(),
        value=None,
        paths=(),
        components={},
        outputs=[
            entries.OutLocation(
                str(tmp_path), (entries.OutFile("a.txt", entries.FileKind.FILE, 0o644, 4, source=str(source)),)
            )
        ],
    )
    entries.store(root, new)
    raw = Path(entries.entry_path(root, "id", "k1")).read_bytes()
    assert b'"a.txt", "file", 420, 4' in raw
    read = entries.read(root, "id", "k1")
    assert read is not None
    assert read.outputs[0][1][0].kind == "file"


def test_history_records_the_outcome_as_a_word(tmp_path):
    root = layout.create_root(str(tmp_path / "project"))
    record = history.RunRecord("t", "id", "a", (), history.Outcome.FAILED, 1.0, 2.0, None, None, None, None, (), ())
    history.write(root, record)
    raw = json.loads(Path(history.record_path(root, "id", "a")).read_bytes())
    assert raw["outcome"] == "failed"
    assert history.read(root, "id", "a") == record


@pytest.mark.parametrize("member", list(history.Outcome))
def test_history_outcomes_are_ok_or_failed(member):
    assert member.value in ("ok", "failed")
