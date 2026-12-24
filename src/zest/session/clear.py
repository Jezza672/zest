"""`zest --cache --clear`: empties the cache.

Kept apart from `session.cache`, so that `zest --cache` doesn't import the eviction and tidy-up modules and what
they use (wiki Architecture §6, *Usage, eviction and the tidy-up*).
"""

from zest.session.loading import Project
from zest.state import evict, layout, tidy
from zest.state.errors import StateError
from zest.state.layout import Layout


def clear(project: Project) -> int:
    """Empty the cache: remove every entry.

    The history, the logs, the `@modifies` records and the outputs in output directories stay.

    Args:
        project: The project the command works in.

    Returns:
        How many entries were removed. They are moved to `trash/`, and a tidy-up that deletes them is started.

    Raises:
        StateError: `.zest/` can't be written, so the cache couldn't be emptied or the record of what was removed
            couldn't be kept.
    """
    try:
        done = evict.clear(Layout(project.root), layout.new_invocation_id())
    except OSError as e:
        raise StateError(
            f"can't clear the cache: {e.strerror or e}\ncheck that `.zest/` can be written and isn't full, then run "
            "`zest --cache --clear` again"
        ) from e
    if done.entries:
        tidy.spawn(project.root)
    return done.entries
