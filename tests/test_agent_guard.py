from __future__ import annotations

import pytest

from forgejo_reviewer.agent import FollowupOutput, ReplyOutput, ReviewOutput, path_violation


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "src/app.py"}),
        ("Read", {"file_path": "{root}/src/app.py"}),
        ("Grep", {"pattern": "/etc/passwd"}),  # a search pattern, not a path
        ("Grep", {"pattern": "x", "path": "src", "glob": "**/*.py"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Glob", {"pattern": "*.md", "path": "{root}"}),
        ("StructuredOutput", {"file_path": "/etc/passwd"}),  # not one of the file tools
    ],
)
def test_calls_inside_the_checkout_are_allowed(tmp_path, tool, tool_input):
    resolved = {k: v.replace("{root}", str(tmp_path)) for k, v in tool_input.items()}
    assert path_violation(tmp_path, tool, resolved) is None


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "/etc/passwd"}),
        ("Read", {"file_path": "/proc/self/environ"}),
        ("Read", {"file_path": "../secret"}),
        ("Read", {"file_path": "src/../../secret"}),
        ("Read", {"file_path": "{root}/../other"}),
        ("Grep", {"pattern": "x", "path": "/data"}),
        ("Grep", {"pattern": "x", "glob": "../**"}),
        ("Glob", {"pattern": "/etc/*"}),
        ("Glob", {"pattern": "~/.claude/*"}),
        ("Glob", {"pattern": "../*"}),
        ("Glob", {"pattern": "*", "path": "/"}),
    ],
)
def test_calls_reaching_outside_the_checkout_are_refused(tmp_path, tool, tool_input):
    resolved = {k: v.replace("{root}", str(tmp_path)) for k, v in tool_input.items()}
    assert path_violation(tmp_path, tool, resolved) is not None


def test_symlink_pointing_outside_is_refused(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "link").symlink_to("/etc")
    assert path_violation(root, "Read", {"file_path": "link/passwd"}) is not None


@pytest.mark.parametrize("schema", [ReviewOutput, FollowupOutput, ReplyOutput])
def test_output_schemas_are_plain_json_schema(schema):
    generated = schema.model_json_schema()
    assert generated["type"] == "object" and generated["properties"]
