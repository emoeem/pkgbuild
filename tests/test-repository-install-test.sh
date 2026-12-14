#!/usr/bin/env bash
set -Eeuo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
script="$root/scripts/repository-install-test.sh"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT INT TERM
mkdir -p "$tmp/bin" "$tmp/repository" "$tmp/incoming/demo" "$tmp/workspace/scripts" "$tmp/state"
cp "$root/scripts/select-incoming-packages.sh" "$tmp/workspace/scripts/"
touch "$tmp/repository/emoeem.db"
printf '[options]\nArchitecture = auto\n' > "$tmp/pacman.conf"
# Incoming packages sit one directory per package base, and the mocked .PKGINFO
# carries the combined `pkgver = <ver>-<pkgrel>` that makepkg writes, so the
# selector is exercised the way a real publish exercises it.
printf 'not a real archive\n' > "$tmp/incoming/demo/demo-1.0-1-x86_64.pkg.tar.zst"
printf '#!/usr/bin/env bash\nexit 0\n' > "$tmp/workspace/scripts/runtime-verify.sh"
chmod +x "$tmp/workspace/scripts/runtime-verify.sh"
export MOCK_LOG="$tmp/state/pacman.log"

# mock pacman:-U 无 --assume-installed 且目标是 demo 时,报外部依赖缺失失败;
# AUR 安装成功后可直接重试；无法安装的外部依赖才走兼容假设。
cat > "$tmp/bin/pacman" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
printf 'pacman %s\n' "$*" >> "$MOCK_LOG"
case "$1" in
  -Syu) exit 0 ;;
  -Sl) printf '%s\n' 'emoeem other-pkg 2.0-1' ;;
  -U)
    if [[ "$*" != *--assume-installed* && "$MOCK_EXTERNAL_DEP_FAIL" == 1 && ! -f "$MOCK_DEP_INSTALLED" ]]; then
      # Pacman 的 provider 询问不带换行,紧随其后的 warning 会挂在同一行行尾;
      # 真实失败(run #11)就是这样丢掉 linuxqq 的,所以这条形态要能被复现。
      if [[ "${MOCK_WARNING_PREFIX:-0}" == 1 ]]; then
        printf 'Enter a number (default=1): '
      fi
      if [[ "${MOCK_SATISFY_ONLY:-0}" == 1 ]]; then
        printf ":: unable to satisfy dependency '%s' required by demo\n" "$MOCK_MISSING_DEP"
      else
        printf 'warning: cannot resolve "%s", a dependency of "demo"\n' "$MOCK_MISSING_DEP"
      fi
      printf 'error: failed to prepare transaction (could not satisfy dependencies)\n'
      exit 1
    fi
    exit 0
    ;;
esac
MOCK
cat > "$tmp/bin/runuser" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
printf 'runuser %s\n' "$*" >> "$MOCK_LOG"
if [[ "$MOCK_YAY_SUCCEEDS" == 1 ]]; then
  touch "$MOCK_DEP_INSTALLED"
  exit 0
fi
exit 1
MOCK
cat > "$tmp/bin/yay" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
printf 'yay %s\n' "$*" >> "$MOCK_LOG"
exit 0
MOCK
cat > "$tmp/bin/id" <<'MOCK'
#!/usr/bin/env bash
[[ "$*" == builder ]] && exit 0
exec /usr/bin/id "$@"
MOCK
cat > "$tmp/bin/bsdtar" <<'MOCK'
#!/usr/bin/env bash
set -Eeuo pipefail
printf 'pkgname = demo\npkgver = 1.0-1\n'
MOCK
chmod +x "$tmp/bin/pacman" "$tmp/bin/runuser" "$tmp/bin/yay" "$tmp/bin/id" "$tmp/bin/bsdtar"

run_test() {
  (
    export PATH="$tmp/bin:$PATH"
    export REPOSITORY_DIR="$tmp/repository" INCOMING_DIR="$tmp/incoming"
    export WORKSPACE_DIR="$tmp/workspace" REPOSITORY_NAME=emoeem
    export PACMAN_CONF="$tmp/pacman.conf"
    export MOCK_MISSING_DEP="$1" MOCK_EXTERNAL_DEP_FAIL="$2"
    export MOCK_DEP_INSTALLED="$tmp/state/dependency-installed"
    export MOCK_YAY_SUCCEEDS="${3:-0}"
    export MOCK_WARNING_PREFIX="${4:-0}" MOCK_SATISFY_ONLY="${5:-0}"
    rm -f "$MOCK_DEP_INSTALLED"
    bash "$script"
  )
}

# AUR 依赖：首次失败 -> yay 真实安装 -> 不使用假设直接重试
: > "$MOCK_LOG"
output="$(run_test astc-encoder 1 1)"
grep -q 'Installing external dependency from configured repositories/AUR: astc-encoder' <<<"$output"
grep -q 'All external dependencies were installed' <<<"$output"
grep -q 'Repository install test passed for 1 package' <<<"$output"
grep -q 'yay -S --needed --asdeps --noconfirm -- astc-encoder' "$MOCK_LOG"
if grep -q -- '--assume-installed=astc-encoder' "$MOCK_LOG"; then
  echo 'AUR dependency was incorrectly assumed installed' >&2
  exit 1
fi
echo 'ok: AUR runtime dependency is installed before the package transaction'

# 回归：warning 与 pacman 的 provider 提示挤在同一行时仍要认出来
: > "$MOCK_LOG"
output="$(run_test linuxqq 1 1 1 0)"
grep -q 'Installing external dependency from configured repositories/AUR: linuxqq' <<<"$output"
grep -q 'All external dependencies were installed' <<<"$output"
grep -q 'yay -S --needed --asdeps --noconfirm -- linuxqq' "$MOCK_LOG"
echo 'ok: warning prefixed by an interactive prompt is still recognised'

# 回归：只有 `:: unable to satisfy dependency` 形态时也要认出外部依赖
: > "$MOCK_LOG"
output="$(run_test linuxqq 1 1 0 1)"
grep -q 'Installing external dependency from configured repositories/AUR: linuxqq' <<<"$output"
grep -q 'yay -S --needed --asdeps --noconfirm -- linuxqq' "$MOCK_LOG"
echo 'ok: unable-to-satisfy lines are recognised as well'

# 外部依赖无法安装时保留兼容行为，但 runtime-verify 仍负责检查 ELF 闭包
: > "$MOCK_LOG"
output="$(run_test linuxqq 1 0)"
grep -q 'assuming installed for package transaction only' <<<"$output"
grep -q 'Repository install test passed for 1 package' <<<"$output"
grep -q -- '--assume-installed=linuxqq' "$MOCK_LOG"
grep -q -- '--ask=4' "$MOCK_LOG"
echo 'ok: unavailable external dependency uses the legacy transaction fallback'

# 本仓库自己的包缺依赖:闸门必须失败(fail closed)
: > "$MOCK_LOG"
if output="$(run_test other-pkg 1 2>&1)"; then
  echo 'expected internal missing dependency to fail' >&2
  exit 1
fi
grep -q 'FAIL: unresolvable dependencies pointing at this repository: other-pkg' <<<"$output"
echo 'ok: missing dependency on a package of this repository fails the gate'

# 无可解析缺失信息时(其他原因失败):不盲目假设,直接失败
: > "$MOCK_LOG"
if output="$(run_test '' 1 2>&1)"; then
  echo 'expected unexplained install failure to fail' >&2
  exit 1
fi
grep -q 'FAIL: the repository could not install its own packages (no unresolvable dependency reported)' <<<"$output"
echo 'ok: unexplained failure still fails the gate'
