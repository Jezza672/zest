"""A `@modifies` task and file contents that the `@modifies` integration tests share.

The task isn't idempotent: each run appends another block to every RTL file, so whether it ran, and how often its
change was applied, shows in the files.
"""

INSERT_ZESTFILE = """
    from pathlib import Path
    from zest import modifies
    from zest_testing import record

    _HERE = Path(__file__).parent

    @modifies("rtl/**/*.sv")
    def insert_block(tag: str = "A"):
        \"\"\"Insert a block into every RTL file.\"\"\"
        record("insert_block", tag=tag)
        for f in sorted((_HERE / "rtl").rglob("*.sv")):
            f.write_text(f.read_text() + f"// block {tag}\\n")
"""

ORIGINAL = "module a;\n"
AFTER_A = "module a;\n// block A\n"
