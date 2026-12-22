#!/bin/zsh
set -eu
cd "${0:A:h}"
(( $# )) || set -- --normal
exec python3 -B refresh_runner.py --local "$@"
