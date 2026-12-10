"""Canonical names in an instance directory."""

MANIFEST_NAME = "kinby.toml"
ENV_NAME = ".env"
SYSTEM_NAME = "SYSTEM.md"
RECAP_NAME = "RECAP.md"
PERMISSIONS_NAME = "permissions.toml"
TOOLS_DIR = "tools"
HOOKS_DIR = "hooks"
SKILLS_DIR = "skills"
SKILL_FILE = "SKILL.md"
SKILLS_LOCK_NAME = "skills-lock.json"
ROUTINES_DIR = "routines"
VIEWS_DIR = "views"
MEMORY_DIR = "memory"
PROFILE_NAME = "profile.md"
GRAPH_DIR = "graph"
WORKSPACE_DIR = "workspace"
STATE_DIR = ".state"
CLAUDE_DIR = "claude"
#: Where agy keeps its config, conversations and token, in the state dir.
AGY_DIR = "agy"
RUNTIME_LOCK_NAME = "runtime.lock"
GITIGNORE_NAME = ".gitignore"
ROUTINE_FILE = "ROUTINE.md"
ROUTINE_CODE_FILE = "run.py"
CODE_DIR = "code"
CODE_PROJECT_NAME = "pyproject.toml"
CODE_VENV_DIR = ".venv"
#: The authored tools exposed from instance code, one module each, named by its tool.
CODE_TOOLS_DIR = "tools"
READ_ONLY_TOOLS_NAME = "read-only-tools.json"
#: Why each MCP server the last turn picked did not start or list its tools, in the state dir.
MCP_FAILURES_NAME = "mcp-failures.json"
#: The tools each MCP server listed at the last turn connected to it, in the state dir.
MCP_TOOLS_NAME = "mcp-tools.json"
#: The authored tools the last turn loaded, in the state dir.
AUTHORED_TOOLS_NAME = "authored-tools.json"
#: The knowledge graph's search index, in the state dir, which the node files rebuild (ADR 0137).
MEMORY_SEARCH_NAME = "memory-search.sqlite"
#: The saved outputs of each open turn, a folder per turn, in the state dir (ADR 0121).
SAVED_OUTPUTS_DIR = "saved-outputs"
