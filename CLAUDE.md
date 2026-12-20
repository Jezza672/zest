# Documentation style

This applies to every kind of documentation in the repository: Markdown files, code comments, docstrings, error messages, help text and test names.

- Document the product, not its development. Documentation is either correct or inconsistent with something else, and where a statement came from doesn't matter.
- Don't write a history log or a diary. Avoid "now", "no longer", "formerly", "previously", "changed from", "added in", "as of <date>", "we decided", "after review", notes on what an earlier draft said, and progress or status commentary.
- Describe the current behaviour as plain fact. When a decision needs explaining, give the reason it holds today, not the story of how it was reached.
- When something changes, rewrite the text as if it had always been this way. Version history belongs in git.

## Writing for a reader who is new to the code

Write every docstring and comment for someone who knows Python and has the code open, but hasn't read the design.

- **Lead with the purpose.** The first sentence of a docstring says what the caller uses the function, class or module for, in words that make sense without the design. "The one writer", "the facts interface" and "step 9" are labels, not descriptions: they mean something only to whoever named them. Say what the thing does instead, for example "Writes everything the user sees on the terminal: …".
- **One fact per sentence.** A docstring that packs the return value, two modes and a caching detail into one sentence can't be followed. Split it: what it's for, then what it returns, then each argument that needs explaining, then what it raises.
- **Define terms or point to their definition.** Words with a special meaning in Zest (keyed, holds, being written, location, entry) are used only when the reader can find out what they mean, from the module docstring or a named wiki section.
- **Every reference resolves.** A reference names a page and section that exist ("wiki Architecture §7, Scheduler"). Don't cite requirement numbers, milestones, review findings or lifecycle step numbers on their own.
- **Every claim is true of the code it describes.** Don't repeat a design slogan ("plain data", "pure") on code it doesn't fit.
- **Don't restate the signature or the name.** `def read_header(...)` needs no "Reads the header". Say what the caller can't see: when it returns None, what it costs, what it assumes.
- **Comments say why.** A comment that narrates the next line is noise. Comment the reason a line has to be there, or the case it handles that isn't obvious.
- **Write plainly.** Avoid stock emphatic phrases, slogans, and "X, not Y" contrasts used for effect. Prefer "doesn't" and "isn't" to "never" unless "never" is meant literally.
- **Name things for what they hold.** A constant or variable name says what the value is for (`MAX_NOT_RUN_LISTED`), not a fragment of the sentence that uses it.

# Code conventions

Docstrings are Google style, with an `Args:` section on every function and examples on everything Zestfile authors use. These and the other rules for writing code (imports, types, enums, guards, naming) are in the wiki's Implementation page, under [Code conventions](https://github.com/Jezza672/zest/wiki/Implementation#code-conventions). Read them before writing code.

# Design documents

User facing documentation is in docs, with the userguide at [docs/Zestfiles.md](docs/Zestfiles.md).
Requirements, architecture, decisions, details and implementation notes are pages of the GitHub wiki. The work to do is in the GitHub issues and milestones, and in the project that tracks them.

@CLAUDE.local.md
