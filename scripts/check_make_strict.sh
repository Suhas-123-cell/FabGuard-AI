#!/usr/bin/env bash
# Checks how the Makefile's recipes run under the GNU Make that runs this (make check-strict).
# The real recipes run with CI unset, as on a developer machine, and with the stub commands in
# scripts/make_strict_stubs/ first on PATH, so it needs no Docker daemon and no network.
set -euo pipefail

cd "$(dirname "$0")/.."

run() {
	env -u CI -u MAKEFLAGS -u MFLAGS -u MAKELEVEL PATH="$PWD/scripts/make_strict_stubs:$PATH" \
		"${MAKE:-make}" --no-print-directory "$@" 2>&1
}

failures=0
report() {
	echo "check-strict: FAIL: $1" >&2
	printf '%s\n' "$2" | sed 's/^/    /' >&2
	failures=$((failures + 1))
}

if ! out="$(run docker-mount-check)"; then
	report "docker-mount-check fails with CI unset" "$out"
fi

[ "$failures" -eq 0 ] || exit 1
echo "check-strict: ok ($("${MAKE:-make}" --version | head -n 1))"
