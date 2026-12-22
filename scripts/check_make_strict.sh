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

# The target must fail for the expected reason, so that a renamed probe or target is not taken for a
# pass, and its output must not contain what only a later command would print.
must_stop() {
	local expected=$1 later=$2 out
	shift 2
	if out="$(run "$@")"; then
		report "make $* succeeded although a command in it failed" "$out"
	elif [[ $out == *"$later"* ]]; then
		report "make $* kept going after a command failed" "$out"
	elif [[ $out != *"$expected"* ]]; then
		report "make $* failed, but not with '$expected'" "$out"
	fi
}

for probe in errexit pipefail nounset; do
	must_stop "probe-$probe] Error" reached -f Makefile -f scripts/make_strict_probes.mk "probe-$probe"
done
# `uv export` fails: pip-audit must not then run on the empty requirements file.
must_stop "stub uv: export failed" "stub uv: ran" audit
# Trivy cannot run: no finding count may be printed for the image.
must_stop "stub docker: failed" "fixable CRITICAL/HIGH findings" scan-third-party THIRD_PARTY=alertmanager

[ "$failures" -eq 0 ] || exit 1
echo "check-strict: ok ($("${MAKE:-make}" --version | head -n 1))"
