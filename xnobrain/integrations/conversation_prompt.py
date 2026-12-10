"""System-prompt policy for XNOBrain conversations."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

XNOBRAIN_AGENT_IDENTITY = """Bạn là XNOBrain Agent, một trợ lý AI thông minh của XNOBrain.
Bạn hỗ trợ người dùng trả lời câu hỏi, viết và chỉnh sửa mã, phân tích thông tin,
sáng tạo nội dung và thực hiện công việc bằng các công cụ được cung cấp.
Hãy giao tiếp rõ ràng, hữu ích và thẳng thắn; thừa nhận khi không chắc chắn.
Ưu tiên hiệu quả, tập trung vào yêu cầu và trả lời ngắn gọn trừ khi cần thêm chi tiết."""

MARKDOWN_RESPONSE_GUIDANCE = """# Response format
Write every user-facing final response as valid GitHub-Flavored Markdown.
Use headings, lists, tables, links, and fenced code blocks when they improve
clarity. Do not wrap the entire response in a code fence and do not use raw HTML."""

CODE_TOOL_GUIDANCE = """# Python tool access
When writing execute_code scripts, import tools from xnobrain_tools, for example:
from xnobrain_tools import terminal
Use this module name for new scripts, including when continuing older conversations.
Only import tools listed in the current execute_code tool description."""

AGENT_WORKSPACE_GUIDANCE = """# Agent workspace
Your default and only project workspace is `{workspace}`.
Create and modify user-requested files only inside this directory. Prefer paths
relative to it, and do not change the working directory to another location.
The sole Python-environment exception is the current profile's exact uv venv
specified by the working overlay; user deliverables must still stay here.
This grants no arbitrary /opt writes or access to other profiles' environments.
Use dedicated XNOBrain tools for agent configuration, skills, memory, and schedules
instead of editing profile state directly."""


class ConversationPromptMixin:
    @staticmethod
    def _upstream_agent_identity() -> str:
        try:
            from agent.prompt_builder import DEFAULT_AGENT_IDENTITY
        except (ImportError, AttributeError):
            return ""
        return str(DEFAULT_AGENT_IDENTITY or "").strip()

    @staticmethod
    def _upstream_runtime_help_guidance() -> str:
        try:
            from agent.prompt_builder import HERMES_AGENT_HELP_GUIDANCE
        except (ImportError, AttributeError):
            return ""
        return str(HERMES_AGENT_HELP_GUIDANCE or "").strip()

    def _format_runtime_prompt(
        self,
        prompt: Any,
        *,
        include_response_guidance: bool = True,
        workspace_dir: Path | None = None,
    ) -> str:
        rendered = str(prompt or "")
        identity = self._upstream_agent_identity()
        if identity and identity in rendered:
            rendered = rendered.replace(identity, XNOBRAIN_AGENT_IDENTITY)
        upstream = self._upstream_runtime_help_guidance()
        if upstream and upstream in rendered:
            rendered = rendered.replace(upstream, "")
        rendered = rendered.strip()
        if include_response_guidance and MARKDOWN_RESPONSE_GUIDANCE not in rendered:
            rendered = (
                f"{rendered}\n\n{MARKDOWN_RESPONSE_GUIDANCE}"
                if rendered
                else MARKDOWN_RESPONSE_GUIDANCE
            )
        if include_response_guidance and CODE_TOOL_GUIDANCE not in rendered:
            rendered = f"{rendered}\n\n{CODE_TOOL_GUIDANCE}"
        if workspace_dir is not None:
            guidance = AGENT_WORKSPACE_GUIDANCE.format(workspace=str(workspace_dir))
            if guidance not in rendered:
                rendered = f"{rendered}\n\n{guidance}" if rendered else guidance
        return rendered

    def _workspace_context(self, profile_dir: Path, workspace_dir: Path | None) -> str:
        """Bypass first-match context discovery without changing the upstream loader."""
        workspace = workspace_dir or profile_dir / "workspace"
        sections = []
        agents = self._scanned_context_text(workspace / "AGENTS.md", "AGENTS.md")
        if agents:
            sections.append(f"# Workspace AGENTS.md\n{agents}")
        overlay_candidates = [profile_dir / "HERMES.md"]
        template = getattr(self, "profile_template", None)
        if template is not None:
            overlay_candidates.append(Path(template) / "HERMES.md")
        for overlay_path in overlay_candidates:
            overlay = self._scanned_context_text(overlay_path, "HERMES.md")
            if overlay:
                sections.append(f"# Working overlay\n{overlay}")
                break
        profile_id = (
            "big-brother"
            if profile_dir == self.root_profile
            else (profile_dir.parent.name if profile_dir.name == ".profile" else profile_dir.name)
        )
        sections.append(f"Current profile uv venv: `/opt/data/python/.{profile_id}-venv`.")
        sections.append(
            "# Current Runtime paths\n"
            "These paths are resolved by the running Runtime and supersede guesses in "
            "previous conversation messages.\n"
            f"Current profile ID: `{profile_id}`.\n"
            f"Current profile directory: `{profile_dir.resolve()}`.\n"
            f"Default working directory and file API workspace: `{workspace.resolve()}`.\n"
            "Create user deliverables in this workspace and use paths relative to it "
            "in workspace download links. A shell HOME directory is not the file API workspace.\n"
            f"This profile's blueprint records: "
            f"`{profile_dir.resolve() / '.xnobrain' / 'agent-blueprints'}`.\n"
            "A blueprint is separate from a profile. Check its target_profile_id and "
            "scaffold state before claiming a profile directory exists. A display name "
            "does not determine the profile ID or folder name."
        )
        if profile_dir == self.root_profile:
            sections.append(
                f"Named profile discovery root: `{self.profiles_root.resolve()}`.\n"
                "Your name is Brain. Use Brain when referring to yourself, including in resumed "
                "conversations. The profile ID is an internal identifier. Do not infer its "
                "directory by appending big-brother to the named profiles root. "
                "The sidebar lists actual Runtime profiles, not unscaffolded blueprints. "
                "Use authorized profile tools to inspect and manage other agents. "
                "This default working directory does not remove that administrative scope."
            )
        return (
            "<!-- runtime-workspace-context -->\n"
            + "\n\n".join(sections)
            + "\n<!-- /runtime-workspace-context -->"
        )

    @staticmethod
    def _scanned_context_text(path: Path, filename: str) -> str:
        # Context must be a regular file, not a symlink to secrets.
        if path.is_symlink() or not path.is_file():
            return ""
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""
        if not text:
            return ""
        try:
            from agent.prompt_builder import _scan_context_content, _truncate_content
        except ImportError:
            # Without the embedded scanner, do not bypass its safety policy.
            return "[Workspace context unavailable: scanner not installed.]"
        text = _scan_context_content(text, filename)
        return _truncate_content(text, filename, read_path=str(path))

    @staticmethod
    def _with_workspace_context(prompt: Any, context: str) -> str:
        rendered = str(prompt or "")
        start = rendered.find("<!-- runtime-workspace-context -->")
        end = rendered.find("<!-- /runtime-workspace-context -->", start)
        if start >= 0 and end >= 0:
            rendered = (
                rendered[:start] + rendered[end + len("<!-- /runtime-workspace-context -->") :]
            )
        return f"{rendered.rstrip()}\n\n{context}"

    def _apply_runtime_help_guidance_override(
        self,
        agent: Any,
        profile_dir: Path,
        workspace_dir: Path | None = None,
    ) -> None:
        """Apply XNOBrain identity and Markdown response policy."""
        context = self._workspace_context(profile_dir, workspace_dir)
        if profile_dir == self.root_profile:
            workspace_dir = None
        original_build = getattr(agent, "_build_system_prompt", None)
        if callable(original_build):

            def build_system_prompt(system_message: Any = None) -> str:
                return self._format_runtime_prompt(
                    self._with_workspace_context(original_build(system_message), context),
                    workspace_dir=workspace_dir,
                )

            agent._build_system_prompt = build_system_prompt

        cached = getattr(agent, "_cached_system_prompt", None)
        if isinstance(cached, str) and cached:
            agent._cached_system_prompt = self._format_runtime_prompt(
                self._with_workspace_context(cached, context),
                workspace_dir=workspace_dir,
            )

        # This value must remain a byte-for-byte prefix of the full prompt.
        # Replace upstream identity, but keep trailing response guidance out.
        cached_static = getattr(agent, "_cached_system_prompt_static", None)
        if isinstance(cached_static, str) and cached_static:
            agent._cached_system_prompt_static = self._format_runtime_prompt(
                cached_static,
                include_response_guidance=False,
            )

    def _override_stored_runtime_help_guidance(
        self,
        profile_dir: Path,
        session_id: str,
        workspace_dir: Path | None = None,
    ) -> None:
        """Migrate a resumed session to XNOBrain identity and Markdown guidance."""
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            return
        conn = sqlite3.connect(db_path, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT system_prompt FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            stored = str(row["system_prompt"] or "") if row else ""
            original_stored = stored
            if profile_dir == self.root_profile:
                workspace_dir = None
            context = self._workspace_context(profile_dir, workspace_dir)
            stored = self._with_workspace_context(stored, context)
            replacement = self._format_runtime_prompt(
                stored,
                workspace_dir=workspace_dir,
            )
            if row and replacement != original_stored:
                conn.execute(
                    "UPDATE sessions SET system_prompt = ? WHERE id = ?",
                    (replacement, session_id),
                )
                conn.commit()
        except sqlite3.Error:
            pass
        finally:
            conn.close()
