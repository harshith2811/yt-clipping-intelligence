"""Turn a `pip install --report` file into a hash-pinned requirements lock (stdout)."""

import json
import sys

with open(sys.argv[1], encoding="utf-8") as fh:
    report = json.load(fh)
for line in sorted(
    f'{i["metadata"]["name"]}=={i["metadata"]["version"]} --hash=sha256:{i["download_info"]["archive_info"]["hashes"]["sha256"]}'
    for i in report["install"]
):
    print(line)
