"""Find runtimes consistently when planning and running managed content."""

import os
import shutil
from typing import Optional

from .paths import os_name


def git_bash() -> Optional[str]:
    """Find Git Bash using Claude Code's Windows registration order."""
    chosen = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if chosen and os.path.basename(chosen).lower() in ("bash.exe", "sh.exe", "bash", "sh") and os.path.exists(chosen):
        return chosen
    for path in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
        if os.path.exists(path):
            return path
    git = shutil.which("git")
    if git:
        path = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe")
        if os.path.exists(path):
            return path
    return None


def bash() -> Optional[str]:
    if os_name() == "windows":
        return git_bash() or shutil.which("bash")
    return shutil.which("bash")
