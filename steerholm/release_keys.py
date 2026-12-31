"""The newest keys file, keys/keys.<n>.txt, as the binary is built with it (a
test keeps the two the same, and the table in docs/reference/release-signatures.mdx). steerholm/signatures.py
says what a keys file is; RELEASING.md how keys are made and changed.

No imports: the release workflow runs this file to read the main keys.
"""

KEYS = """\
"""

if __name__ == "__main__":
    # One per line, "<kind> <key>": the keys the release workflow signs with.
    for line in KEYS.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "main":
            print(parts[1], parts[2])
