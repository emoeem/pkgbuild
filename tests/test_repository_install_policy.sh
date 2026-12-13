#!/usr/bin/env bash
set -Eeuo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
install_test="$root/scripts/repository-install-test.sh"

# FFmpeg's rolling ABI dependencies must be resolved again in the clean
# publication container. Build-time ldd alone only sees the build dependency
# set and cannot catch a SONAME change that happened before publication.
heavy_default="$(sed -nE 's/^heavy_default="([^"]*)"$/\1/p' "$install_test")"
[[ -n "$heavy_default" ]] || {
    echo "repository-install-test.sh has no default heavy-package policy" >&2
    exit 1
}
if [[ " $heavy_default " == *" ffmpeg-full "* ]]; then
    echo "ffmpeg-full must not be skipped by the publication install test" >&2
    exit 1
fi

grep -Fq 'runtime-verify.sh' "$root/scripts/repository-install-test.sh"
grep -Fq 'ldd "$target$file"' "$root/scripts/runtime-verify.sh"

printf 'FFmpeg publication runtime gate policy passed.\n'
