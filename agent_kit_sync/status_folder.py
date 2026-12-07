"""Create the status folder every machine uses under its projects folder.

Rules and hooks in the config repo refer to `<projects>/_status/exclusions.md` and
`<projects>/_status/state/commitments.md`. This module creates the two folders and a starter
commitments file when they are missing. It never moves, renames, merges, or deletes anything.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

STATUS_NAME = "_status"
RETIRED_NAME = "status"

STARTER_COMMITMENTS = """# Company commitments

This is this machine's company-commitments list. It has not been gathered yet. The open-loops sweep fills it.
"""


@dataclass
class Provisioned:
    created: List[Path] = field(default_factory=list)
    retired_name_found: List[Path] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def provision(projects) -> Provisioned:
    """Make `<projects>/_status/state` and a starter `commitments.md`, leaving anything present as it is.

    Creates a missing projects folder only when its parent exists, and reports an error otherwise. Reports `<projects>/status` when it exists and leaves it alone.
    """
    result = Provisioned()
    if projects is None:
        return result
    projects = Path(projects)
    try:
        if not projects.is_dir():
            # Create only the projects folder itself, and only inside a parent that exists, so an
            # unmounted drive or volume is never filled with a new tree.
            if not projects.parent.is_dir():
                result.errors.append(f"{projects} does not exist, and neither does its parent folder (an unmounted drive or volume?), so nothing was created")
                return result
            projects.mkdir()
            result.created.append(projects)
    except FileExistsError:
        pass
    except OSError as error:
        result.errors.append(f"{projects}: {error}")
        return result
    retired = projects / RETIRED_NAME
    if os.path.lexists(retired):
        result.retired_name_found.append(retired)
    state = projects / STATUS_NAME / "state"
    for folder in (projects / STATUS_NAME, state):
        if os.path.lexists(folder):
            continue
        try:
            folder.mkdir()
            result.created.append(folder)
        except FileExistsError:
            pass
        except OSError as error:
            result.errors.append(f"{folder}: {error}")
            return result
    commitments = state / "commitments.md"
    if os.path.lexists(commitments):
        if not commitments.is_file():
            result.errors.append(f"{commitments} exists but is not a readable file (a folder or a link to nothing?); agent-kit-sync left it as it is")
        return result
    try:
        # Exclusive create: a file that appears between the check and the write is never replaced.
        descriptor = os.open(commitments, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        return result
    except OSError as error:
        result.errors.append(f"{commitments}: {error}")
        return result
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(STARTER_COMMITMENTS)
    except OSError as error:
        # This call made the file, so a partial one is removed; the next sync then writes it again.
        try:
            os.unlink(commitments)
        except OSError:
            pass
        result.errors.append(f"{commitments}: {error}")
        return result
    result.created.append(commitments)
    return result
