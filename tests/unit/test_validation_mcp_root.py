"""The MCP refusal for a workspace outside its root says how to change the root."""

import asyncio

from rlm.validation.mcp import handle as handle_validation


def test_outside_root_refusal_names_the_root_and_the_setting(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "elsewhere"
    root.mkdir()
    outside.mkdir()
    request = {"workspace": str(outside), "argv": ["true"], "image": "sha256:" + "a" * 64}
    result = asyncio.run(handle_validation("validation_diagnose", {"request": request}, root))
    text = result.content[0].text
    assert result.is_error is True
    assert "outside operator-configured MCP root" in text
    assert str(root.resolve()) in text
    assert "SNIPARA_SANDBOX_VALIDATION_WORKSPACE" in text


def _diagnose(root, workspace):
    request = {"workspace": str(workspace), "argv": ["true"], "image": "sha256:" + "a" * 64}
    return asyncio.run(handle_validation("validation_diagnose", {"request": request}, root))


def test_agent_worktrees_under_claude_or_codex_are_reachable(tmp_path):
    root = tmp_path / "root"
    for parent in (".claude", ".codex"):
        worktree = root / "repo" / parent / "worktrees" / "sweet-wilson"
        worktree.mkdir(parents=True)
        result = _diagnose(root, worktree)
        assert "excluded source directory" not in result.content[0].text


def test_other_excluded_directories_on_the_way_stay_refused(tmp_path):
    root = tmp_path / "root"
    for relative in (
        "repo/.ssh/keys",
        "repo/.claude/settings",
        "repo/.claude/worktrees",
        "repo/.claude/worktrees/x/.aws/inner",
        "repo/node_modules/pkg",
    ):
        workspace = root / relative
        workspace.mkdir(parents=True)
        result = _diagnose(root, workspace)
        assert result.is_error is True, relative
        assert "excluded source directory" in result.content[0].text, relative
