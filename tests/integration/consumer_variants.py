"""Batch independent HTTP consumer runs without reconstructing compiler requests."""
import fcntl
import json
from pathlib import Path
import subprocess
import sys


def main(executable, action, target, *args):
    # The real generator reads the compiler's stdin directly, including all
    # declaration metadata and preparation context. Keep generator stderr intact.
    generated = subprocess.run([executable], stdin=sys.stdin.buffer,
                               stdout=subprocess.PIPE, check=True)
    response = json.loads(generated.stdout)
    if response["format"] != 1:
        raise ValueError(f"Unexpected HTTP consumer response format: {response['format']}")

    if action == "collect":
        # Any case can finish last. Count completed requests, not diagnostics:
        # a single rejection may carry several. The fixture owns and resets this file.
        (case_count,) = args
        if not response["diagnostics"] or response["generated_sources"]:
            raise ValueError("HTTP rejection fixture did not return diagnostics alone")
        with Path(target).open("a+") as pending:
            fcntl.flock(pending, fcntl.LOCK_EX)
            pending.write(json.dumps(response["diagnostics"]) + "\n")
            pending.seek(0)
            batches = pending.readlines()
        response["diagnostics"] = (
            [item for batch in batches for item in json.loads(batch)]
            if len(batches) == int(case_count) else []
        )
    elif action == "namespace":
        # Multiple successful generators can share one native fixture as long
        # as their output namespaces are distinct. Leave all bodies untouched.
        for unit in response["generated_sources"]:
            declaration, separator, body = unit["source"].partition("\n")
            if declaration != "namespace generated/http-server" or not separator:
                raise ValueError(f"Unexpected HTTP consumer namespace: {declaration}")
            unit["source"] = f"namespace {target}\n" + body
    else:
        raise ValueError(f"Unknown fixture action: {action}")
    json.dump(response, sys.stdout)


if __name__ == "__main__":
    main(*sys.argv[1:])
