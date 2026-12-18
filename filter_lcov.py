#!/usr/bin/env python3
import os
import re
import sys
import argparse

# Locate all crate roots dynamically.
ROOT = os.environ.get("GITHUB_WORKSPACE", os.getcwd())

def parse_args():
    parser = argparse.ArgumentParser(description="Filter LCOV data for Rust tests.")
    parser.add_argument("--input", default="lcov.info", help="Input LCOV file")
    parser.add_argument("--output", default="lcov.filtered.info", help="Output LCOV file")
    parser.add_argument(
        "--delete-unfiltered",
        action="store_true",
        default=False,
        help="Delete the original LCOV file after filtering (recommended for Codecov)",
    )
    return parser.parse_args()

def find_source_roots(root):
    """Find all subdirectories that contain Cargo.toml + src/."""
    src_dirs = []
    for dirpath, dirnames, filenames in os.walk(root):
        if "Cargo.toml" in filenames and "src" in dirnames:
            src_dirs.append(os.path.join(dirpath, "src"))
    return src_dirs

SRC_DIRS = find_source_roots(ROOT)
if not SRC_DIRS:
    print("⚠️  No src directories found under repository root", file=sys.stderr)
else:
    print(f"🔎 Found source roots: {', '.join(SRC_DIRS)}", file=sys.stderr)

TEST_FN_PATTERN = re.compile(r"^\s*#\[test\]\s*$")
FN_DEF_PATTERN = re.compile(r"^\s*fn\s+([A-Za-z0-9_]+)")

# Matches #[cfg(test)] with optional spaces.
TEST_MOD_PATTERN = re.compile(r"^\s*#\[cfg\s*\(\s*test\s*\)\s*\]")

# Matches mod tests { possibly with spaces, and with an optional visibility
# qualifier such as `pub`, `pub(crate)`, `pub(super)`, or `pub(in path)`.
# Without the qualifier support, a `#[cfg(test)] pub(crate) mod tests { ... }`
# block was never recognized, so its non-#[test] helper functions and nested
# declarations stayed in the coverage report.
MOD_DEF_PATTERN = re.compile(r"^\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+tests\s*\{")

# A char literal: one character or one escape sequence between single quotes.
# A `'` that does not start one begins a lifetime or a loop label (`'a`,
# `'static`, `'outer:`), which needs no skipping.
CHAR_LITERAL_PATTERN = re.compile(
    r"'(?:\\(?:x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f_]{1,8}\}|.)|[^\\'\n])'"
)

# The start of a raw string literal: `r`, `br` or `cr`, any number of `#`,
# then `"`. A raw identifier (`r#match`) has no `"` after its `#`.
RAW_STRING_START_PATTERN = re.compile(r'[bc]?r(#*)"')


def is_ident_char(c: str) -> bool:
    return c.isalnum() or c == "_"


def find_block_end(lines, start):
    """Return the index just past the line holding the `}` that closes a block.

    The block's opening `{` ends the line before `lines[start]`. Braces inside
    comments, string literals (raw ones included) and char literals do not
    count: a lone `}` in one of them would otherwise end the block early, and
    a lone `{` would carry it past its real end. Returns `len(lines)` if the
    block never closes.
    """
    depth = 1

    # The literal or comment the scan is inside, carried from line to line:
    # None, "block" (with `comment_depth`, since block comments nest), "str",
    # or "raw" (with `raw_end`, the `"` and `#`s that close it).
    mode = None
    comment_depth = 0
    raw_end = ""

    for k in range(start, len(lines)):
        line = lines[k]
        n = len(line)
        i = 0
        while i < n:
            if mode == "block":
                if line.startswith("*/", i):
                    comment_depth -= 1
                    if comment_depth == 0:
                        mode = None
                    i += 2
                elif line.startswith("/*", i):
                    comment_depth += 1
                    i += 2
                else:
                    i += 1
                continue

            if mode == "str":
                if line[i] == "\\":
                    i += 2
                elif line[i] == '"':
                    mode = None
                    i += 1
                else:
                    i += 1
                continue

            if mode == "raw":
                if line.startswith(raw_end, i):
                    mode = None
                    i += len(raw_end)
                else:
                    i += 1
                continue

            c = line[i]
            prev = line[i - 1] if i > 0 else ""

            if line.startswith("//", i):
                break

            if line.startswith("/*", i):
                mode = "block"
                comment_depth = 1
                i += 2
                continue

            if c in "rbc" and not is_ident_char(prev):
                m = RAW_STRING_START_PATTERN.match(line, i)
                if m:
                    mode = "raw"
                    raw_end = '"' + m.group(1)
                    i = m.end()
                    continue

            if c == '"':
                mode = "str"
                i += 1
                continue

            if c == "'":
                m = CHAR_LITERAL_PATTERN.match(line, i)
                i = m.end() if m else i + 1
                continue

            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return k + 1

            i += 1

    return len(lines)


def normalize_path(p: str) -> str:
    """Normalize LCOV and filesystem paths for consistent matching."""

    # Windows paths (from both os.walk and LCOV SF: records) use backslashes;
    # fold them to forward slashes so matching behaves the same on all
    # platforms. Without this, every Windows path fell through to its bare
    # basename, and files sharing a basename in different directories collided
    # in the test-module-range dict.
    p = p.replace("\\", "/")

    if "/src/" in p:
        return p[p.find("/src/") :]
    return os.path.basename(p)

def find_test_functions():
    """Return a set of #[test] function names across all src directories."""
    tests = set()
    for src_dir in SRC_DIRS:
        for dirpath, _, filenames in os.walk(src_dir):
            for fname in filenames:
                if not fname.endswith(".rs"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                for i, line in enumerate(lines[:-1]):
                    if TEST_FN_PATTERN.match(line):
                        m = FN_DEF_PATTERN.match(lines[i + 1])
                        if m:
                            tests.add(m.group(1))
    return tests

def find_test_module_ranges():
    """Return {filepath: [(start_line, end_line), ...]} for #[cfg(test)] mod tests blocks."""
    mod_ranges = {}
    for src_dir in SRC_DIRS:
        for dirpath, _, filenames in os.walk(src_dir):
            for fname in filenames:
                if not fname.endswith(".rs"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()

                i = 0
                ranges = []
                while i < len(lines):

                    # Look for #[cfg(test)].
                    if TEST_MOD_PATTERN.match(lines[i]):

                        # Look ahead up to 5 lines for "mod tests {".
                        for j in range(i + 1, min(i + 6, len(lines))):
                            if MOD_DEF_PATTERN.match(lines[j]):
                                start = j + 1
                                k = find_block_end(lines, start)
                                end = k
                                ranges.append((start + 1, end))
                                i = k
                                break
                    i += 1
                if ranges:
                    mod_ranges[normalize_path(path)] = ranges
    return mod_ranges

def in_test_module(file_path, line_num, test_mod_ranges):
    if file_path not in test_mod_ranges:
        return False
    for start, end in test_mod_ranges[file_path]:
        if start <= line_num <= end:
            return True
    return False

def filter_lcov(infile, outfile, test_funcs, test_mod_ranges):
    skip_block = False
    current_file = None
    excluded_fns = 0
    excluded_lines = 0
    excluded_files = set()

    # Names of functions whose FN: record was dropped because it lies inside a
    # test module. FNDA: records carry no line number, so they can only be
    # matched by name; without this, a helper's FN: line was stripped but its
    # FNDA: line survived, leaving an orphaned record in the output.
    excluded_fn_names = set()

    for line in infile:
        if line.startswith("SF:"):
            current_file = normalize_path(line.strip().split("SF:")[1])
            skip_block = "/tests/" in current_file or current_file.endswith("/tests.rs")
            excluded_fn_names = set()
            if skip_block:
                excluded_files.add(current_file)
        elif line.startswith("end_of_record"):
            skip_block = False
            excluded_fn_names = set()

        if skip_block:
            continue

        # Remove function-level data.
        if line.startswith(("FN:", "FNDA:")):
            fn_name = line.strip().split(",")[-1]
            if fn_name in test_funcs or fn_name in excluded_fn_names:
                excluded_fns += 1
                continue
            m = re.match(r"FN:(\d+),", line)
            if m and in_test_module(current_file, int(m.group(1)), test_mod_ranges):
                excluded_fns += 1
                excluded_fn_names.add(fn_name)
                continue

        # Remove line coverage inside test modules.
        if line.startswith("DA:"):
            parts = line.strip().split(",")
            try:
                line_num = int(parts[0][3:])
                if in_test_module(current_file, line_num, test_mod_ranges):
                    excluded_lines += 1
                    continue
            except ValueError:
                pass

        outfile.write(line)

    return excluded_files, excluded_fns, excluded_lines

def main():
    args = parse_args()
    test_funcs = find_test_functions()
    test_mod_ranges = find_test_module_ranges()
    print(f"🔍 Found {len(test_funcs)} #[test] functions", file=sys.stderr)
    print(f"🔍 Found {sum(len(v) for v in test_mod_ranges.values())} test modules", file=sys.stderr)

    with open(args.input, "r", encoding="utf-8") as infile, open(args.output, "w", encoding="utf-8") as outfile:
        excluded_files, excluded_fns, excluded_lines = filter_lcov(infile, outfile, test_funcs, test_mod_ranges)

    print(f"🧹 Excluded {len(excluded_files)} test files", file=sys.stderr)
    print(f"🧹 Excluded {excluded_fns} test functions", file=sys.stderr)
    print(f"🧹 Excluded {excluded_lines} test lines", file=sys.stderr)
    print(f"✅ Wrote filtered LCOV to {args.output}", file=sys.stderr)

    # Remove unfiltered file if so requested.
    if args.delete_unfiltered:
        try:
            os.remove(args.input)
            print(f"🧽 Deleted unfiltered coverage file: {args.input}", file=sys.stderr)
        except Exception as e:
            print(f"⚠️  Could not delete {args.input}: {e}", file=sys.stderr)

if __name__ == "__main__":
    main()
