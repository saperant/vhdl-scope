#!/usr/bin/env bash
# Build the development image (localhost/vhdl-scope-dev), or run a command in it.
#
#   build.sh                 build the image
#   build.sh run CMD ARGS    run CMD in the image with this checkout mounted
#
# ENGINE picks the tool: podman when it is installed, docker otherwise.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(dirname "$here")"
engine="${ENGINE:-$(command -v podman >/dev/null 2>&1 && echo podman || echo docker)}"
image="localhost/vhdl-scope-dev:latest"

if [ "${1:-}" = "run" ]; then
    shift
    # as the invoking user, so that what a command writes into the checkout is theirs
    exec $engine run --rm --user "$(id -u):$(id -g)" -v "$root:/workspaces/vhdl-scope:Z" "$image" "$@"
fi
exec $engine build -t "$image" -f "$here/Containerfile" "$here"
