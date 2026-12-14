#!/usr/bin/env bash

[ -n "${BASH_VERSION:-}" ] || {
  printf '%s\n' "Error: install.sh requires bash. Run 'bash install.sh' or pipe it into bash." >&2
  exit 1
}

set -euo pipefail

# Keep the optional canary credential in this shell, not in child environments.
GITHUB_METADATA_TOKEN="${OPENSRE_INSTALL_GITHUB_TOKEN:-}"
unset OPENSRE_INSTALL_GITHUB_TOKEN

if [ -t 1 ]; then
  COLOR_RESET=$'\033[0m'
  COLOR_RED=$'\033[31m'
  COLOR_GREEN=$'\033[32m'
  COLOR_YELLOW=$'\033[33m'
  COLOR_GRAY=$'\033[90m'
  SUCCESS_MARK="✓"
else
  COLOR_RESET=""
  COLOR_RED=""
  COLOR_GREEN=""
  COLOR_YELLOW=""
  COLOR_GRAY=""
  SUCCESS_MARK="Success:"
fi

REPO="${OPENSRE_INSTALL_REPO:-Tracer-Cloud/opensre}"
DEFAULT_INSTALL_DIR="${HOME}/.local/bin"
USER_INSTALL_DIR_CANDIDATES="${OPENSRE_USER_INSTALL_DIR_CANDIDATES:-$HOME/.local/bin:$HOME/bin}"
SYSTEM_INSTALL_DIR_CANDIDATES="${OPENSRE_SYSTEM_INSTALL_DIR_CANDIDATES:-/opt/homebrew/bin:/usr/local/bin:/opt/local/bin}"
INSTALL_DIR="${OPENSRE_INSTALL_DIR:-}"
INSTALL_DIR_OVERRIDE=0
INSTALL_CHANNEL="${OPENSRE_INSTALL_CHANNEL:-main}"
INSTALL_CHANNEL_EXPLICIT=0
INSTALL_ORIGIN=""
[ -n "${OPENSRE_INSTALL_CHANNEL:-}" ] && INSTALL_CHANNEL_EXPLICIT=1
MAIN_RELEASE_TAG="${OPENSRE_MAIN_RELEASE_TAG:-main-build}"
BIN_NAME="opensre"
requested_version="${OPENSRE_VERSION:-}"

[ -n "$INSTALL_DIR" ] && INSTALL_DIR_OVERRIDE=1
requested_version="${requested_version#v}"

log() {
  printf '%s\n' "$*"
}

muted() {
  printf '%s%s%s\n' "${COLOR_GRAY:-}" "$*" "${COLOR_RESET:-}"
}

warn() {
  printf '%sWarning:%s %s\n' "${COLOR_YELLOW:-}" "${COLOR_RESET:-}" "$*" >&2
}

die() {
  printf '%sError:%s %s\n' "${COLOR_RED:-}" "${COLOR_RESET:-}" "$*" >&2
  exit 1
}

success() {
  printf '%s%s %s%s\n' "${COLOR_GREEN:-}" "${SUCCESS_MARK:-Success:}" "$*" "${COLOR_RESET:-}"
}

install_verbose() {
  case "${OPENSRE_INSTALL_VERBOSE:-}" in
    1|true|TRUE|yes|YES)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

is_interactive_status_terminal() {
  [ -t 2 ] && [ "${TERM:-}" != "dumb" ] && ! install_verbose
}

animate_dots() {
  local label="$1"
  local dot_count=1
  local dots

  while :; do
    case "$dot_count" in
      1) dots="." ;;
      2) dots=".." ;;
      *) dots="..." ;;
    esac
    printf '\r\033[K%s%s%s%s' \
      "${COLOR_GRAY:-}" "$label" "$dots" "${COLOR_RESET:-}" >&2
    dot_count=$((dot_count % 3 + 1))
    sleep 0.4
  done
}

finish_dots() {
  local dots_pid="$1"
  local label="$2"

  kill "$dots_pid" 2>/dev/null || true
  wait "$dots_pid" 2>/dev/null || true
  printf '\r\033[K%s%s...%s\n\033[?25h' \
    "${COLOR_GRAY:-}" "$label" "${COLOR_RESET:-}" >&2
}

run_with_dots() {
  local label="$1"
  shift

  if ! is_interactive_status_terminal; then
    printf '%s%s...%s\n' \
      "${COLOR_GRAY:-}" "$label" "${COLOR_RESET:-}" >&2
    "$@"
    return
  fi

  local dots_pid
  local status

  printf '\033[?25l' >&2
  animate_dots "$label" &
  dots_pid=$!
  trap 'finish_dots "$dots_pid" "$label"; exit 130' INT TERM

  if "$@"; then
    status=0
  else
    status=$?
  fi

  finish_dots "$dots_pid" "$label"
  trap - INT TERM
  return "$status"
}

usage() {
  cat <<'EOF'
Usage: install.sh [--main] [--release] [--version <version>] [--install-dir <path>] [-lp | -gh | -dc]

Installs the OpenSRE CLI.

Options:
  --main                Install the latest build published from the main branch (default).
  --release             Install the latest versioned release instead of main.
  --version <version>   Install a specific versioned release (for example 2026.4.29).
  --install-dir <path>  Install into a specific directory.
  -lp                   Installation command from the landing page.
  -gh                   Installation command from the GitHub README.
  -dc                   Installation command from the documentation.
  -h, --help            Show this help text.

Examples:
  curl -fsSL https://install.opensre.com | bash
  curl -fsSL https://install.opensre.com | bash -s -- -lp
  curl -fsSL https://install.opensre.com | bash -s -- -gh
  curl -fsSL https://install.opensre.com | bash -s -- -dc
  curl -fsSL https://install.opensre.com | bash -s -- --main
  curl -fsSL https://install.opensre.com | bash -s -- --version 2026.4.29
EOF
}

parse_args() {
  local origin
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -lp|-gh|-dc)
        case "$1" in
          -lp) origin="landing_page" ;;
          -gh) origin="github" ;;
          -dc) origin="documentation" ;;
        esac
        [ -z "$INSTALL_ORIGIN" ] || [ "$INSTALL_ORIGIN" = "$origin" ] \
          || die "Specify only one installation origin (-lp, -gh, or -dc)."
        INSTALL_ORIGIN="$origin"
        ;;
      --main)
        INSTALL_CHANNEL="main"
        INSTALL_CHANNEL_EXPLICIT=1
        ;;
      --release)
        INSTALL_CHANNEL="release"
        INSTALL_CHANNEL_EXPLICIT=1
        ;;
      --version)
        [ "$#" -ge 2 ] || die "--version requires a value."
        requested_version="${2#v}"
        shift
        ;;
      --install-dir)
        [ "$#" -ge 2 ] || die "--install-dir requires a value."
        INSTALL_DIR="$2"
        INSTALL_DIR_OVERRIDE=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        die "Unknown argument: $1"
        ;;
    esac
    shift
  done

  case "$INSTALL_CHANNEL" in
    release|main) ;;
    *)
      die "Unsupported install channel: ${INSTALL_CHANNEL}"
      ;;
  esac

  if [ -n "$requested_version" ] && [ "$INSTALL_CHANNEL" = "main" ] && [ "$INSTALL_CHANNEL_EXPLICIT" -eq 0 ]; then
    INSTALL_CHANNEL="release"
  fi

  if [ "$INSTALL_CHANNEL" = "main" ] && [ -n "$requested_version" ]; then
    die "--version cannot be combined with --main."
  fi
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "'$1' is required but was not found in PATH."
}

skip_github_cli_install() {
  case "${OPENSRE_SKIP_GH_INSTALL:-}" in
    1|true|TRUE|yes|YES|on|ON)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

ensure_github_cli() {
  # Soft dependency for github_cli chat tools. Never fails the OpenSRE install.
  [ -n "${gh_install_pid:-}" ] || start_github_cli_install
  if [ -n "${gh_install_pid:-}" ]; then
    if run_with_dots "Installing GitHub CLI (gh) for OpenSRE GitHub tools" wait "$gh_install_pid"; then
      gh_install_pid=""
      if [ "${gh_install_method:-}" = "release" ]; then
        success "Installed GitHub CLI (gh) to ${INSTALL_DIR}/gh"
      else
        success "Installed GitHub CLI (gh) via Homebrew"
      fi
      return 0
    fi
    gh_install_pid=""
    warn "Could not install GitHub CLI (gh) automatically."
    print_github_cli_install_hint
    return 0
  fi

  if command -v gh >/dev/null 2>&1 || [ -x "${INSTALL_DIR:-}/gh" ]; then
    if install_verbose; then
      log "GitHub CLI (gh) already installed: $(command -v gh || printf '%s' "${INSTALL_DIR}/gh")"
    fi
    return 0
  fi

  if skip_github_cli_install; then
    warn "GitHub CLI (gh) is not on PATH; skipped install because OPENSRE_SKIP_GH_INSTALL is set."
  else
    warn "GitHub CLI (gh) is not installed."
  fi
  print_github_cli_install_hint
}

github_cli_install_needed() {
  ! command -v gh >/dev/null 2>&1 \
    && [ ! -x "${INSTALL_DIR:-}/gh" ] \
    && ! skip_github_cli_install \
    && { command -v brew >/dev/null 2>&1 || github_cli_release_platform >/dev/null; }
}

start_github_cli_install() {
  # Installing gh is independent of the OpenSRE download, so it runs
  # alongside it; ensure_github_cli waits for it. Homebrew keeps gh upgradable
  # where it exists; its auto-update alone costs ~10s and only refreshes
  # formulae that a soft dependency does not need to be the newest of.
  # Elsewhere on Linux, distro archives lack a current gh (Ubuntu's apt has
  # none until GitHub's repo is added, which needs sudo), so the official
  # static build goes beside opensre instead.
  github_cli_install_needed || return 0
  if command -v brew >/dev/null 2>&1; then
    gh_install_method="homebrew"
    (
      trap '' HUP
      HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ENV_HINTS=1 \
        brew install gh
    ) </dev/null >/dev/null 2>&1 &
  else
    gh_install_method="release"
    install_github_cli_release </dev/null >/dev/null 2>&1 &
  fi
  gh_install_pid=$!
}

github_cli_release_platform() {
  # gh names its Linux builds by Go architecture.
  [ "${platform:-}" = "linux" ] || return 1
  case "${target_arch:-}" in
    x64) printf 'linux_amd64\n' ;;
    arm64) printf 'linux_arm64\n' ;;
    *) return 1 ;;
  esac
}

github_cli_latest_tag() {
  # The release page redirect names the tag without spending the GitHub API
  # rate limit that the OpenSRE metadata lookup needs.
  local location
  location="$(
    curl --silent --show-error --fail --connect-timeout 20 --max-time 60 \
      -o /dev/null -w '%{redirect_url}' "https://github.com/cli/cli/releases/latest"
  )" || return 1
  case "${location##*/}" in
    v[0-9]*) printf '%s\n' "${location##*/}" ;;
    *) return 1 ;;
  esac
}

install_github_cli_release() {
  # Checksum-verified against the release's own checksums file, the same trust
  # the OpenSRE archive gets. Fails closed: no verifier means no gh.
  local suffix tag version asset gh_dir releases="https://github.com/cli/cli/releases/download"

  command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 || return 1
  suffix="$(github_cli_release_platform)" || return 1
  tag="$(github_cli_latest_tag)" || return 1
  version="${tag#v}"
  asset="gh_${version}_${suffix}.tar.gz"
  gh_dir="${tmp_dir}/gh"
  mkdir -p "$gh_dir" || return 1

  download_to "${releases}/${tag}/${asset}" "${gh_dir}/${asset}" || return 1
  download_to "${releases}/${tag}/gh_${version}_checksums.txt" "${gh_dir}/checksums.txt" || return 1
  awk -v name="$asset" '$2 == name' "${gh_dir}/checksums.txt" > "${gh_dir}/${asset}.sha256"
  [ -s "${gh_dir}/${asset}.sha256" ] || return 1
  verify_checksum "${gh_dir}/${asset}.sha256" "${gh_dir}/${asset}" || return 1

  tar -xzf "${gh_dir}/${asset}" -C "$gh_dir" "${asset%.tar.gz}/bin/gh" || return 1
  mkdir -p "$INSTALL_DIR" || return 1
  install_binary "${gh_dir}/${asset%.tar.gz}/bin/gh" "${INSTALL_DIR}/gh.new.$$" || return 1
  mv -f "${INSTALL_DIR}/gh.new.$$" "${INSTALL_DIR}/gh"
}

print_github_cli_install_hint() {
  # Copy-pasteable commands for the package manager this machine has. Bare
  # ``apt install gh`` fails on stock Ubuntu/Debian images: gh comes from
  # GitHub's apt repository, which has to be added first.
  local sudo_cmd="sudo "
  local keyring="/etc/apt/keyrings/githubcli-archive-keyring.gpg"
  local rpm_repo="https://cli.github.com/packages/rpm/gh-cli.repo"
  local -a steps=()

  [ "$(id -u 2>/dev/null || printf '1')" != "0" ] || sudo_cmd=""

  if [ "${platform:-}" = "darwin" ]; then
    command -v brew >/dev/null 2>&1 || steps+=("# Install Homebrew first: https://brew.sh")
    steps+=("brew install gh")
  elif command -v apt-get >/dev/null 2>&1; then
    steps+=(
      "${sudo_cmd}mkdir -p -m 755 /etc/apt/keyrings"
      "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | ${sudo_cmd}tee ${keyring} >/dev/null"
      "${sudo_cmd}chmod go+r ${keyring}"
      "echo \"deb [arch=\$(dpkg --print-architecture) signed-by=${keyring}] https://cli.github.com/packages stable main\" | ${sudo_cmd}tee /etc/apt/sources.list.d/github-cli.list >/dev/null"
      "${sudo_cmd}apt-get update && ${sudo_cmd}apt-get install -y gh"
    )
  elif command -v dnf5 >/dev/null 2>&1; then
    steps+=(
      "${sudo_cmd}dnf install -y dnf5-plugins"
      "${sudo_cmd}dnf config-manager addrepo --from-repofile=${rpm_repo}"
      "${sudo_cmd}dnf install -y gh"
    )
  elif command -v dnf >/dev/null 2>&1; then
    steps+=(
      "${sudo_cmd}dnf install -y 'dnf-command(config-manager)'"
      "${sudo_cmd}dnf config-manager --add-repo ${rpm_repo}"
      "${sudo_cmd}dnf install -y gh"
    )
  elif command -v yum >/dev/null 2>&1; then
    steps+=(
      "${sudo_cmd}yum install -y yum-utils"
      "${sudo_cmd}yum-config-manager --add-repo ${rpm_repo}"
      "${sudo_cmd}yum install -y gh"
    )
  elif command -v zypper >/dev/null 2>&1; then
    steps+=(
      "${sudo_cmd}zypper addrepo ${rpm_repo}"
      "${sudo_cmd}zypper ref"
      "${sudo_cmd}zypper install -y gh"
    )
  elif command -v pacman >/dev/null 2>&1; then
    steps+=("${sudo_cmd}pacman -S --noconfirm github-cli")
  elif command -v apk >/dev/null 2>&1; then
    steps+=("${sudo_cmd}apk add github-cli")
  fi

  if [ "${#steps[@]}" -gt 0 ]; then
    printf '  OpenSRE GitHub chat tools need it. Install it with:\n' >&2
    printf '    %s\n' "${steps[@]}" >&2
  else
    printf '  OpenSRE GitHub chat tools need it.\n' >&2
  fi
  printf '  Other platforms and options: https://github.com/cli/cli#installation\n' >&2
}

require_prerequisites() {
  need_cmd curl
  need_cmd grep
  need_cmd mktemp
  need_cmd sed
  need_cmd tr
  need_cmd uname
}

github_status_retryable() {
  # 403/429 are GitHub's rate-limit responses from shared CI addresses.
  # Other 4xx responses (a missing tag, for example) are final.
  case "$1" in
    403|408|429|500|502|503|504|000|"")
      return 0
      ;;
  esac
  return 1
}

github_retry_after() {
  local header_file="$1"
  local value=""

  command -v awk >/dev/null 2>&1 || return 0
  value="$(
    tr -d '\r' < "$header_file" \
      | awk 'tolower($1) == "retry-after:" { wait = $2 } END { print wait }' \
      | tr -cd '0-9'
  )"
  [ -n "$value" ] || return 0
  # Ignore a non-numeric or multi-minute directive; exponential backoff still runs.
  [ "${#value}" -le 2 ] || return 0
  value=$((10#$value))
  if [ "$value" -ge 1 ] && [ "$value" -le 60 ]; then
    printf '%s\n' "$value"
  fi
}

github_curl() {
  local url="$1"
  local destination="$2"
  local http1="$3"
  local auth_token="${4:-}"
  shift 4

  local attempt=1
  local max_attempts=6
  local body_file header_file http_code retry_after delay
  local -a protocol=()
  local -a extra=("$@")

  # Release archives hit curl 92 (HTTP/2 PROTOCOL_ERROR) from GitHub.
  # Metadata stays on curl's default HTTP version: forcing HTTP/1.1 there
  # changes a different request class than the archive failures.
  if [ "$http1" = "http1" ]; then
    protocol+=(--http1.1)
  fi

  body_file="$(mktemp)"
  header_file="$(mktemp)"

  while true; do
    # Empty arrays must stay safe with set -u on bash 3.2.
    if [ -n "$auth_token" ]; then
      http_code="$(
        printf 'header = "Authorization: Bearer %s"\n' "$auth_token" |
          curl --silent --location \
            --connect-timeout 20 --max-time 180 \
            ${protocol[@]+"${protocol[@]}"} \
            -D "$header_file" \
            -o "$body_file" \
            -w '%{http_code}' \
            ${extra[@]+"${extra[@]}"} \
            --config - \
            "$url" || true
      )"
    else
      http_code="$(
        curl --silent --location \
          --connect-timeout 20 --max-time 180 \
          ${protocol[@]+"${protocol[@]}"} \
          -D "$header_file" \
          -o "$body_file" \
          -w '%{http_code}' \
          ${extra[@]+"${extra[@]}"} \
          "$url" || true
      )"
    fi
    http_code="${http_code//[[:space:]]/}"

    case "$http_code" in
      200|201|204)
        if [ -n "$destination" ]; then
          mv "$body_file" "$destination"
        else
          cat "$body_file"
          rm -f "$body_file"
        fi
        rm -f "$header_file"
        return 0
        ;;
    esac

    # An invalid canary token should fall back immediately instead of spending
    # the public rate limit on retries with credentials GitHub will reject.
    if [ -n "$auth_token" ] && { [ "$http_code" = "401" ] || [ "$http_code" = "403" ]; }; then
      rm -f "$body_file" "$header_file"
      return 22
    fi

    if ! github_status_retryable "$http_code" || [ "$attempt" -ge "$max_attempts" ]; then
      if [ -n "$http_code" ] && [ "$http_code" != "000" ]; then
        printf 'curl: (22) The requested URL returned error: %s\n' "$http_code" >&2
      else
        printf 'curl: (56) GitHub request failed before a response\n' >&2
      fi
      rm -f "$body_file" "$header_file"
      return 22
    fi

    retry_after="$(github_retry_after "$header_file")"
    delay=$((2 ** attempt))
    if [ "$delay" -gt 32 ]; then
      delay=32
    fi
    if [ -n "$retry_after" ]; then
      delay="$retry_after"
    fi
    warn "GitHub request failed (HTTP ${http_code:-transport}); retrying in ${delay}s."
    sleep "$delay"
    attempt=$((attempt + 1))
  done
}

download_to() {
  local url="$1"
  local destination="$2"

  github_curl "$url" "$destination" http1 ""
}

download_text() {
  local url="$1"
  local github_token="${GITHUB_METADATA_TOKEN:-}"

  if [ -n "$github_token" ]; then
    local authenticated_response
    if authenticated_response="$(
      github_curl "$url" "" "" "$github_token" \
        -H "Accept: application/vnd.github+json" \
        -H "User-Agent: opensre-install-script" 2>/dev/null
    )"; then
      printf '%s' "$authenticated_response"
      return
    fi
    warn "Authenticated GitHub metadata lookup failed; retrying without credentials."
  fi

  github_curl "$url" "" "" "" \
    -H "Accept: application/vnd.github+json" \
    -H "User-Agent: opensre-install-script"
}

fetch_release_json() {
  local version="${1:-}"
  local api_url

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    api_url="https://api.github.com/repos/${REPO}/releases/tags/${MAIN_RELEASE_TAG}"
  elif [ -n "$version" ]; then
    api_url="https://api.github.com/repos/${REPO}/releases/tags/v${version}"
  else
    api_url="https://api.github.com/repos/${REPO}/releases/latest"
  fi

  download_text "$api_url"
}

extract_tag_name() {
  local release_json="$1"

  printf '%s\n' "$release_json" | sed -n '/"tag_name"[[:space:]]*:/{
    s/.*"tag_name":[[:space:]]*"v\{0,1\}\([^"]*\)".*/\1/p
    q
  }'
}

release_has_asset() {
  local release_json="$1"
  local asset_name="$2"

  printf '%s' "$release_json" | tr -d '\r\n\t ' | grep -F "\"name\":\"${asset_name}\"" >/dev/null 2>&1
}

build_archive_name() {
  local version="$1"
  local asset_arch="$2"
  local archive_version="$version"

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    archive_version="main"
  fi

  if [ "$platform" = "windows" ]; then
    printf 'opensre_%s_windows-%s.zip\n' "$archive_version" "$asset_arch"
    return
  fi

  printf 'opensre_%s_%s-%s.tar.gz\n' "$archive_version" "$platform" "$asset_arch"
}

path_has_dir() {
  case ":$PATH:" in
    *":$1:"*)
      return 0
      ;;
  esac

  return 1
}

is_candidate_dir_writable() {
  local dir="$1"
  local parent_dir

  if [ -d "$dir" ]; then
    [ -w "$dir" ]
    return
  fi

  parent_dir="${dir%/*}"
  [ -n "$parent_dir" ] || parent_dir="/"
  [ -d "$parent_dir" ] && [ -w "$parent_dir" ]
}

is_python_venv_bin_dir() {
  # Never symlink the release binary into an active virtualenv's bin/.
  # Contributors often have ``.venv/bin`` first on PATH (``uv run`` / ``make``);
  # linking there replaces the editable console script and breaks the checkout.
  local dir="$1"
  local parent=""

  case "$dir" in
    */.venv/bin|*/.venv/Scripts|*/venv/bin|*/venv/Scripts|*/.virtualenv/bin)
      return 0
      ;;
  esac

  parent="${dir%/*}"
  if [ -n "$parent" ] && [ -f "${parent}/pyvenv.cfg" ]; then
    return 0
  fi

  return 1
}

select_writable_path_candidate_from_list() {
  local candidate_list="$1"
  local old_ifs="$IFS"
  local dir

  IFS=':'
  for dir in $candidate_list; do
    case "$dir" in
      /*) ;;
      *) continue ;;
    esac
    if is_python_venv_bin_dir "$dir"; then
      continue
    fi
    if path_has_dir "$dir" && is_candidate_dir_writable "$dir"; then
      printf '%s\n' "$dir"
      IFS="$old_ifs"
      return 0
    fi
  done
  IFS="$old_ifs"

  return 1
}

resolve_install_dir() {
  local existing_bin=""
  local existing_dir=""

  if [ -n "$INSTALL_DIR" ]; then
    return
  fi

  if [ "$platform" = "windows" ]; then
    INSTALL_DIR="$DEFAULT_INSTALL_DIR"
    return
  fi

  if command -v opensre >/dev/null 2>&1; then
    existing_bin="$(command -v opensre || true)"
    existing_dir="${existing_bin%/*}"

    if [ -n "$existing_dir" ] \
      && ! is_python_venv_bin_dir "$existing_dir" \
      && path_has_dir "$existing_dir" \
      && is_candidate_dir_writable "$existing_dir"; then
      INSTALL_DIR="$existing_dir"
      return
    fi
  fi

  if INSTALL_DIR="$(select_writable_path_candidate_from_list "$USER_INSTALL_DIR_CANDIDATES")"; then
    return
  fi

  if INSTALL_DIR="$(select_writable_path_candidate_from_list "$SYSTEM_INSTALL_DIR_CANDIDATES")"; then
    return
  fi

  INSTALL_DIR="$DEFAULT_INSTALL_DIR"
}

ps_escape() {
  printf '%s' "$1" | sed "s/'/''/g"
}

to_windows_path() {
  local posix_path="$1"

  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$posix_path"
    return
  fi

  die "PowerShell archive extraction requires 'cygpath' when 'unzip' is unavailable."
}

extract_zip() {
  local archive_path="$1"
  local destination_dir="$2"
  local archive_for_ps
  local destination_for_ps

  if command -v unzip >/dev/null 2>&1; then
    unzip -q "$archive_path" -d "$destination_dir"
    return
  fi

  archive_for_ps="$(ps_escape "$(to_windows_path "$archive_path")")"
  destination_for_ps="$(ps_escape "$(to_windows_path "$destination_dir")")"

  if command -v powershell.exe >/dev/null 2>&1; then
    powershell.exe -NoLogo -NoProfile -NonInteractive -Command \
      "Expand-Archive -LiteralPath '$archive_for_ps' -DestinationPath '$destination_for_ps' -Force" \
      >/dev/null
    return
  fi

  if command -v pwsh >/dev/null 2>&1; then
    pwsh -NoLogo -NoProfile -NonInteractive -Command \
      "Expand-Archive -LiteralPath '$archive_for_ps' -DestinationPath '$destination_for_ps' -Force" \
      >/dev/null
    return
  fi

  die "A zip extractor is required on Windows. Install 'unzip' or run the PowerShell installer."
}

extract_archive() {
  local archive_path="$1"
  local destination_dir="$2"

  if [ "$platform" = "windows" ]; then
    extract_zip "$archive_path" "$destination_dir"
    return
  fi

  need_cmd tar
  tar -xzf "$archive_path" -C "$destination_dir"
}

verify_checksum() {
  local checksum_path="$1"
  local archive_path="$2"
  local archive_dir
  local checksum_name
  local normalized_checksum_path
  local expected
  local actual

  archive_dir="${archive_path%/*}"
  checksum_name="${checksum_path##*/}"
  normalized_checksum_path="${checksum_path}.normalized"

  tr -d '\r' < "$checksum_path" > "$normalized_checksum_path"
  checksum_path="$normalized_checksum_path"
  checksum_name="${checksum_path##*/}"

  # A mismatch returns 1 so the caller decides whether it is final.
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$archive_dir" && sha256sum -c "$checksum_name") >/dev/null || return 1
    return
  fi

  if command -v shasum >/dev/null 2>&1; then
    (cd "$archive_dir" && shasum -a 256 -c "$checksum_name") >/dev/null || return 1
    return
  fi

  if command -v openssl >/dev/null 2>&1; then
    expected="$(sed -n 's/^\([0-9A-Fa-f]\{64\}\)[[:space:]][[:space:]]*.*/\1/p' "$checksum_path")"
    [ -n "$expected" ] || die "Checksum file '${checksum_name}' is malformed."

    actual="$(openssl dgst -sha256 "$archive_path" | sed 's/^.*= //')"
    [ "$expected" = "$actual" ] || return 1
    return
  fi

  die "No checksum verifier found (sha256sum, shasum, or openssl); refusing to install an unverified archive."
}

binary_app_root() {
  local binary_path="$1"
  local binary_dir

  binary_dir="${binary_path%/*}"
  if [ -d "${binary_dir}/_internal" ]; then
    printf '%s\n' "$binary_dir"
    return 0
  fi

  return 1
}

install_binary() {
  local source_path="$1"
  local destination_path="$2"

  if command -v install >/dev/null 2>&1; then
    install -m 0755 "$source_path" "$destination_path"
    return
  fi

  cp "$source_path" "$destination_path"
  chmod 0755 "$destination_path" 2>/dev/null || true
}

# Install is two renames with the checks in between: stage the extracted tree
# under INSTALL_DIR, verify it there, then swap it into place. A binary that
# fails its checks never replaces a working install, and nothing is copied:
# macOS caches signature validation per file, so a renamed tree keeps what the
# checks (and the later warm-up) paid for while a copied tree is validated
# again on the user's first launch.

stage_binary() {
  local source_path="$1"
  local app_root=""

  mkdir -p "$INSTALL_DIR"
  if [ "$platform" != "windows" ] && app_root="$(binary_app_root "$source_path")"; then
    stage_binary_app "$app_root"
    return
  fi

  stage_single_binary "$source_path"
}

stage_binary_app() {
  local app_root="$1"
  local staged_dir="${INSTALL_DIR}/.${BIN_NAME}-app.new.$$"

  rm -rf "$staged_dir"
  mv "$app_root" "$staged_dir"
  chmod -R u+rwX,go+rX "$staged_dir" 2>/dev/null || true
  printf '%s\n' "${staged_dir}/${BIN_NAME}"
}

stage_single_binary() {
  local source_path="$1"
  local staged_path="${INSTALL_DIR}/${BIN_NAME}.new.$$"

  install_binary "$source_path" "$staged_path"
  printf '%s\n' "$staged_path"
}

staged_binary_is_app() {
  [ "${1%/*}" != "$INSTALL_DIR" ]
}

activate_staged_binary() {
  local staged_path="$1"
  local destination_path="$2"
  local app_destination_dir="${INSTALL_DIR}/.${BIN_NAME}-app"
  local app_old_dir="${app_destination_dir}.old.$$"

  if ! staged_binary_is_app "$staged_path"; then
    mv -f "$staged_path" "$destination_path"
    return
  fi

  rm -rf "$app_old_dir"
  if [ -e "$app_destination_dir" ]; then
    mv "$app_destination_dir" "$app_old_dir"
  fi
  mv "${staged_path%/*}" "$app_destination_dir"
  rm -rf "$app_old_dir"

  rm -f "$destination_path"
  ln -s "$app_destination_dir/${BIN_NAME}" "$destination_path"
}

discard_staged_binary() {
  local staged_path="$1"

  if staged_binary_is_app "$staged_path"; then
    rm -rf "${staged_path%/*}"
  else
    rm -f "$staged_path"
  fi
}

download_and_verify_checksum() {
  local checksum_path="$1"
  local archive_path="$2"

  # The checksum download started alongside the archive (start_release_downloads).
  # Returns 2 when the checksum arrived but does not match the archive.
  wait "$checksum_pid" || return 1
  verify_checksum "$checksum_path" "$archive_path" || return 2
}

prepare_and_verify_binary() {
  local binary_path="$1"
  local extraction_dir="$2"
  local expected_version="${3:-}"

  # macOS: clear quarantine and re-adhoc-sign onedir libs+binary. Stale or
  # post-mutation signatures otherwise SIGKILL --version (exit 137,
  # CODESIGNING / Invalid Page) on consumer Macs.
  clear_macos_quarantine "$extraction_dir"
  resign_macos_onedir_adhoc "$binary_path"

  if [ -n "$expected_version" ]; then
    verify_binary_version "$binary_path" "$expected_version"
  else
    verify_binary_version "$binary_path"
  fi
  # Runs on the staged tree under INSTALL_DIR, which is renamed into place
  # afterwards, so the validation paid here is the validation the user's
  # first launch would otherwise pay.
}

warm_first_launch() {
  local binary_path="$1"

  # Codesign-cache warm-up is Darwin-only; Linux/Windows have no equivalent
  # and would otherwise pay for a full registry/verifier/skills import.
  [ "$(uname -s 2>/dev/null || true)" = "Darwin" ] || return 0

  # macOS validates each Mach-O image on first load (~0.2s each, serialized
  # system-wide) and caches the result per file. ``--version`` loads only a
  # few images; the smoke imports the whole tool registry and loads nearly all
  # of them, so the user's first ``opensre`` starts warm instead of paying ~6s
  # of validation. It runs detached after activation: a failed warm-up never
  # blocked activation, and the installer should not wait on it. The activated
  # tree is the staged tree renamed, so the cache lands on the files the user
  # runs. SIGHUP is ignored so closing the terminal does not cut it short.
  ( trap '' HUP; package_smoke_quiet "$binary_path" ) </dev/null >/dev/null 2>&1 &
  warm_pid=$!
}

package_smoke_quiet() {
  # The smoke prints a JSON summary; only its exit status matters here.
  # Only the completed install should record the one-time installation event.
  OPENSRE_ANALYTICS_DISABLED=1 "$1" _package-smoke >/dev/null 2>&1
}

verify_staged_binary() {
  local staged_path="$1"

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    prepare_and_verify_binary "$staged_path" "${staged_path%/*}"
  else
    prepare_and_verify_binary "$staged_path" "${staged_path%/*}" "$version"
  fi
}

get_binary_path_from_archive() {
  local extraction_root="$1"
  local binary_name="$2"
  local direct_binary_path
  local binary_candidates=()
  local binary_locations

  direct_binary_path="${extraction_root}/${binary_name}"
  if [ -f "$direct_binary_path" ]; then
    printf '%s\n' "$direct_binary_path"
    return
  fi

  need_cmd find

  while IFS= read -r candidate; do
    binary_candidates+=("$candidate")
  done < <(find "$extraction_root" -type f -name "$binary_name")

  case "${#binary_candidates[@]}" in
    1)
      printf '%s\n' "${binary_candidates[0]}"
      ;;
    0)
      die "Archive did not contain '${binary_name}'."
      ;;
    *)
      binary_locations="$(printf '%s, ' "${binary_candidates[@]}")"
      binary_locations="${binary_locations%, }"
      die "Found multiple '${binary_name}' files after extraction: ${binary_locations}"
      ;;
  esac
}

verify_binary_version() {
  local binary_path="$1"
  local expected_version="${2:-}"
  local version_output
  local version_status
  local actual_version

  set +e
  version_output="$("$binary_path" --version 2>&1)"
  version_status=$?
  set -e

  if [ "$version_status" -ne 0 ]; then
    printf 'Failed to execute %s --version (exit %s).\n' "${binary_path##*/}" "$version_status" >&2
    if [ -n "$version_output" ]; then
      printf 'Command output:\n%s\n' "$version_output" >&2
    else
      printf 'Command output: <empty>\n' >&2
    fi
    # 137 = 128+SIGKILL. On Darwin this is often CODESIGNING / Invalid Page for
    # a broken adhoc main-build artifact (not a missing quarantine xattr).
    if [ "$version_status" -eq 137 ] && [ "$(uname -s 2>/dev/null || true)" = "Darwin" ]; then
      printf 'Hint: exit 137 on macOS usually means the kernel killed the binary for an invalid code signature (adhoc main-build). Check Console DiagnosticReports for "Code Signature Invalid", re-download a notarized release, or install from source/uv.\n' >&2
    fi
    print_binary_diagnostics "$binary_path"
    return 1
  fi

  actual_version="$(printf '%s\n' "$version_output" | sed -n 's/.*\([0-9][0-9][0-9][0-9]\.[0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -n 1)"

  if [ -z "$expected_version" ]; then
    if [ -n "$actual_version" ]; then
      printf '%s\n' "$actual_version"
    else
      printf 'main\n'
    fi
    return
  fi

  case "$version_output" in
    *"$expected_version"*)
      printf '%s\n' "$expected_version"
      ;;
    *)
      if [ -n "$requested_version" ] || [ -z "$actual_version" ]; then
        die "Downloaded binary version mismatch. Expected '${expected_version}' but got: ${version_output}"
      fi

      warn "Latest release metadata reports v${expected_version}, but the downloaded binary reports v${actual_version}. Installing the verified binary anyway."
      printf '%s\n' "$actual_version"
      ;;
  esac
}

clear_macos_quarantine() {
  local target_path="$1"

  # Only relevant on Darwin; no-op elsewhere / when xattr is missing.
  [ "$(uname -s 2>/dev/null || true)" = "Darwin" ] || return 0
  command -v xattr >/dev/null 2>&1 || return 0
  [ -e "$target_path" ] || return 0
  xattr -dr com.apple.quarantine "$target_path" >/dev/null 2>&1 || true
}

resign_macos_onedir_adhoc() {
  local binary_path="$1"
  local bundle_dir
  local jobs

  # PyInstaller onedir: post-build dylib rewrites (or a stale CI signature) leave
  # Invalid Page codesign faults. Consumer Macs SIGKILL --version (exit 137).
  # Sign nested libs first, then the main binary (same order as release.yml).
  [ "$(uname -s 2>/dev/null || true)" = "Darwin" ] || return 0
  command -v codesign >/dev/null 2>&1 || return 0
  [ -f "$binary_path" ] || return 0
  bundle_dir="$(cd "$(dirname "$binary_path")" && pwd)"
  clear_macos_quarantine "$bundle_dir"
  # Nested libs are independent; parallelize with a small cap so large hosts
  # do not stampede the disk. The main binary stays serial and last.
  jobs="$(sysctl -n hw.ncpu 2>/dev/null || printf '4')"
  if [ "$jobs" -gt 4 ]; then
    jobs=4
  fi
  if [ "$jobs" -lt 1 ]; then
    jobs=1
  fi
  find "$bundle_dir" -type f \( -name '*.dylib' -o -name '*.so' -o -name '*.so.*' \) -print0 \
    | xargs -0 -P "$jobs" -n 1 codesign --force --sign - >/dev/null 2>&1 \
    || true
  codesign --force --sign - "$binary_path" >/dev/null 2>&1 || true
}

print_binary_diagnostics() {
  local binary_path="$1"

  printf 'Binary diagnostics:\n' >&2
  printf '  path: %s\n' "$binary_path" >&2
  if command -v uname >/dev/null 2>&1; then
    printf '  system: %s\n' "$(uname -a 2>/dev/null || true)" >&2
  fi
  if command -v ls >/dev/null 2>&1; then
    ls -l "$binary_path" >&2 2>/dev/null || true
  fi
  if command -v file >/dev/null 2>&1; then
    file "$binary_path" >&2 2>/dev/null || true
  fi
  if command -v xattr >/dev/null 2>&1; then
    printf '  xattr: %s\n' "$(xattr -l "$binary_path" 2>/dev/null || printf '(none)')" >&2
  fi
  if [ "$platform" = "linux" ] && command -v ldd >/dev/null 2>&1; then
    ldd "$binary_path" >&2 2>/dev/null || true
  fi
}

configure_path() {
  case ":$PATH:" in
    *":${INSTALL_DIR}:"*)
      return
      ;;
  esac

  if [ "$platform" = "windows" ]; then
    warn "'${INSTALL_DIR}' is not in PATH for this shell. Add it to Git Bash or Windows PATH to run ${BIN_NAME:-opensre} from any terminal."
    return
  fi

  local rc_file=""
  local path_line=""
  local shell_name
  shell_name="${SHELL##*/}"

  case "$shell_name" in
    zsh)
      rc_file="${HOME}/.zshrc"
      path_line="export PATH=\"${INSTALL_DIR}:\$PATH\""
      ;;
    bash)
      if [ "$platform" = "darwin" ]; then
        rc_file="${HOME}/.bash_profile"
      else
        rc_file="${HOME}/.bashrc"
      fi
      path_line="export PATH=\"${INSTALL_DIR}:\$PATH\""
      ;;
    fish)
      rc_file="${HOME}/.config/fish/config.fish"
      path_line="fish_add_path \"${INSTALL_DIR}\""
      ;;
    *)
      log "Add ${INSTALL_DIR} to PATH to run ${BIN_NAME:-opensre} from any terminal."
      return
      ;;
  esac

  path_rc_file="$rc_file"
  local rc_dir="${rc_file%/*}"
  [ "$rc_dir" != "$rc_file" ] && [ ! -d "$rc_dir" ] && mkdir -p "$rc_dir"

  if [ -f "$rc_file" ] && grep -qF "${INSTALL_DIR}" "$rc_file"; then
    muted "PATH already configured in ${rc_file}"
    return
  fi

  local marker="# Added by opensre installer"
  if [ -f "$rc_file" ] && grep -qF "$marker" "$rc_file" && grep -qF "${INSTALL_DIR}" "$rc_file"; then
    muted "PATH already configured in ${rc_file}"
    return
  fi

  printf '\n%s\n%s\n' "$marker" "$path_line" >> "$rc_file"
  muted "PATH configured in ${rc_file}"
}

ensure_on_path() {
  # Instant, so no progress animation: its dots would interleave with the
  # result lines printed here.
  if path_has_dir "$INSTALL_DIR"; then
    muted "PATH already configured"
    return
  fi

  configure_path
  if link_into_shell_path; then
    muted "Linked ${BIN_NAME} into ${shell_path_link_dir} so it runs in this shell"
  fi
}

link_into_shell_path() {
  # A piped installer cannot change its parent shell's PATH, and the rc file
  # only reaches new shells. A link in a system dir that is already on PATH
  # makes opensre (and a gh installed beside it) run in this shell too. That
  # dir is not user-writable (or it would have been INSTALL_DIR), so this
  # needs passwordless sudo, as on EC2 and most cloud images; sudo is never
  # allowed to prompt. An explicit --install-dir opts out.
  local dir name link_dir=""
  local old_ifs="$IFS"

  [ "${INSTALL_DIR_OVERRIDE:-0}" -eq 0 ] || return 1
  [ "${platform:-}" != "windows" ] || return 1
  command -v sudo >/dev/null 2>&1 || return 1
  IFS=':'
  for dir in ${SYSTEM_INSTALL_DIR_CANDIDATES:-}; do
    if [ -d "$dir" ] && path_has_dir "$dir"; then
      link_dir="$dir"
      break
    fi
  done
  IFS="$old_ifs"
  [ -n "$link_dir" ] || return 1
  sudo -n true >/dev/null 2>&1 || return 1

  for name in "$BIN_NAME" gh; do
    [ -x "${INSTALL_DIR}/${name}" ] || continue
    # Never replace a real binary someone else put there; links are ours.
    if [ -e "${link_dir}/${name}" ] && [ ! -L "${link_dir}/${name}" ]; then
      [ "$name" != "$BIN_NAME" ] || return 1
      continue
    fi
    sudo -n ln -sfn "${INSTALL_DIR}/${name}" "${link_dir}/${name}" >/dev/null 2>&1 || return 1
  done
  shell_path_link_dir="$link_dir"
}

will_launch_setup() {
  # Mirrors launch_setup_after_install: setup opens right after this install
  # on an interactive terminal unless OPENSRE_AUTO_LAUNCH turned it off.
  auto_setup_enabled && [ -t 0 ] && [ -t 1 ]
}

path_fix_note() {
  # What this shell still needs before a bare ``opensre`` resolves; empty when
  # the install directory is already on its PATH.
  local rc_display

  if path_has_dir "$INSTALL_DIR" || [ -n "${shell_path_link_dir:-}" ]; then
    return 0
  fi
  if [ -n "${path_rc_file:-}" ]; then
    case "$path_rc_file" in
      "$HOME"/*) rc_display="~/${path_rc_file#"$HOME"/}" ;;
      *) rc_display="$path_rc_file" ;;
    esac
    printf '%s\n' "Run 'source ${rc_display}' (or open a new terminal)"
    return 0
  fi
  printf '%s\n' "Add ${INSTALL_DIR} to PATH"
}

print_get_started() {
  local path_note
  path_note="$(path_fix_note)"

  if will_launch_setup; then
    # Telling the user to run opensre while this script is about to open it
    # reads as two instructions; say what happens next instead. Setup opens
    # through the binary's full path, so the PATH note still has to reach the
    # user for the next time they type opensre in this shell.
    log "${COLOR_YELLOW:-}Next: sign in from your browser, then OpenSRE opens here in this terminal.${COLOR_RESET:-}"
    if [ -n "$path_note" ]; then
      log "${COLOR_YELLOW:-}After that, ${path_note} so '${BIN_NAME}' is found next time.${COLOR_RESET:-}"
    fi
    return
  fi
  if [ -z "$path_note" ]; then
    log "${COLOR_YELLOW:-}Run '${BIN_NAME}' to get started!${COLOR_RESET:-}"
    return
  fi
  log "${COLOR_YELLOW:-}${path_note}, then run '${BIN_NAME}' to get started!${COLOR_RESET:-}"
}

cleanup() {
  # A failed install must not leave downloads running. A Homebrew gh install
  # is left alone: interrupting Homebrew mid-pour can leave a broken keg.
  stop_background_job "${archive_pid:-}"
  stop_background_job "${checksum_pid:-}"
  [ "${gh_install_method:-}" != "release" ] || stop_background_job "${gh_install_pid:-}"
  if [ -n "${tmp_dir:-}" ] && [ -d "$tmp_dir" ]; then
    rm -rf "$tmp_dir"
  fi
}

detect_platform() {
  local os
  local arch

  os="$(uname -s)"
  arch="$(uname -m)"

  case "$os" in
    Linux)
      platform="linux"
      ;;
    Darwin)
      platform="darwin"
      ;;
    MINGW*|MSYS*|CYGWIN*)
      platform="windows"
      BIN_NAME="opensre.exe"
      log "Detected Windows environment (${os})."
      ;;
    *)
      die "Unsupported operating system: $os"
      ;;
  esac

  case "$arch" in
    x86_64|amd64)
      target_arch="x64"
      ;;
    arm64|aarch64)
      target_arch="arm64"
      ;;
    *)
      die "Unsupported architecture: $arch"
      ;;
  esac
}

resolve_release_metadata() {
  version="$requested_version"
  release_tag=""

  release_json="$(fetch_release_json "$version")" || {
    if [ "$INSTALL_CHANNEL" = "main" ]; then
      die "Failed to query main build metadata from GitHub."
    fi

    die "Failed to query release metadata from GitHub."
  }

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    release_tag="$(extract_tag_name "$release_json")"
  else
    if [ -z "$version" ]; then
      version="$(extract_tag_name "$release_json")"
    fi
    release_tag="v${version}"
  fi

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    [ -n "$release_tag" ] || die "Failed to determine the main build tag."
  else
    [ -n "$version" ] || die "Failed to determine the release version."
  fi
}

select_archive_asset() {
  local fallback_archive

  asset_arch="$target_arch"
  archive="$(build_archive_name "$version" "$asset_arch")"

  if [ "$platform" = "windows" ] && [ "$target_arch" = "arm64" ] && ! release_has_asset "$release_json" "$archive"; then
    fallback_archive="$(build_archive_name "$version" "x64")"

    if release_has_asset "$release_json" "$fallback_archive"; then
      asset_arch="x64"
      archive="$fallback_archive"
      warn "Windows ARM64 artifact is not published for v${version}; falling back to the x64 build."
    fi
  fi

  if release_has_asset "$release_json" "$archive"; then
    return
  fi

  if [ "$INSTALL_CHANNEL" = "main" ]; then
    die "Main build release does not include asset '${archive}'."
  fi

  die "Release v${version} does not include asset '${archive}'."
}

prepare_download() {
  download_url="https://github.com/${REPO}/releases/download/${release_tag}/${archive}"
  checksum_asset="${archive}.sha256"

  if [ "$asset_arch" != "$target_arch" ]; then
    log "Using release asset built for ${platform}/${asset_arch}."
  fi
  if install_verbose; then
    log "  ${download_url}"
  fi
}

dir_available_kib() {
  local dir="$1"
  local avail

  command -v df >/dev/null 2>&1 || return 1
  avail="$(df -Pk "$dir" 2>/dev/null | awk 'NR==2 { print $4 }')"
  [ -n "$avail" ] || return 1
  printf '%s\n' "$avail"
}

select_temp_base_dir() {
  local min_kib="$1"
  local candidate
  local avail

  for candidate in "${TMPDIR:-}" "${HOME:-}/.cache" /var/tmp /tmp; do
    [ -n "$candidate" ] || continue
    [ -d "$candidate" ] || continue
    is_candidate_dir_writable "$candidate" || continue

    avail="$(dir_available_kib "$candidate")" || continue
    if [ "$avail" -ge "$min_kib" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done

  return 1
}

create_temp_workspace() {
  local temp_base_dir
  local min_kib=524288

  need_cmd mktemp

  if temp_base_dir="$(select_temp_base_dir "$min_kib")"; then
    tmp_dir="$(mktemp -d "${temp_base_dir%/}/opensre-install.XXXXXX")"
  else
    warn "Could not find a temp directory with at least 512MB free; falling back to the system default and hoping for the best."
    tmp_dir="$(mktemp -d)"
  fi

  trap cleanup EXIT
}

stop_background_job() {
  local pid="$1"
  local child

  [ -n "$pid" ] || return 0
  # github_curl runs curl in a command substitution, so the job's own pid is a
  # subshell; stop its children too or curl keeps downloading after exit.
  if command -v pgrep >/dev/null 2>&1; then
    for child in $(pgrep -P "$pid" 2>/dev/null || true); do
      stop_background_job "$child"
    done
  fi
  kill "$pid" 2>/dev/null || true
}

start_release_downloads() {
  local url="$1"
  local name="$2"

  # The checksum is tiny and may not be published; its errors surface later
  # only when the release metadata says it exists.
  download_to "$url" "${tmp_dir}/${name}" &
  archive_pid=$!
  download_to "${url}.sha256" "${tmp_dir}/${name}.sha256" 2>/dev/null &
  checksum_pid=$!
  started_download_url="$url"
}

prefetch_release_archive() {
  local tag
  local name

  # When the asset URL is known without the release metadata (the main build,
  # or a pinned --version), start the download now so the metadata lookup
  # overlaps it. Windows is excluded: its ARM64 build can fall back to x64,
  # which only the metadata decides.
  [ "$platform" != "windows" ] || return 0
  if [ "$INSTALL_CHANNEL" = "main" ]; then
    tag="$MAIN_RELEASE_TAG"
  elif [ -n "$requested_version" ]; then
    tag="v${requested_version}"
  else
    return 0
  fi

  name="$(build_archive_name "$requested_version" "$target_arch")"
  start_release_downloads "https://github.com/${REPO}/releases/download/${tag}/${name}" "$name"
}

download_release_archive() {
  local download_label

  archive_path="${tmp_dir}/${archive}"
  if [ "$INSTALL_CHANNEL" = "main" ]; then
    download_label="Downloading OpenSRE main build for ${platform}-${asset_arch}"
  else
    download_label="Downloading OpenSRE v${version} for ${platform}-${asset_arch}"
  fi

  if [ "${started_download_url:-}" != "$download_url" ]; then
    stop_background_job "${archive_pid:-}"
    stop_background_job "${checksum_pid:-}"
    start_release_downloads "$download_url" "$archive"
  fi

  run_with_dots "$download_label" wait "$archive_pid" \
    || die "Failed to download '${archive}'."
  archive_pid=""
}

verify_release_checksum() {
  local checksum_path
  local status=0

  if release_has_asset "$release_json" "$checksum_asset"; then
    checksum_path="${tmp_dir}/${checksum_asset}"
    run_with_dots "Fetching and verifying checksum" \
      download_and_verify_checksum "$checksum_path" "$archive_path" \
      || status=$?
    checksum_pid=""
    # A mismatch returns 1 so the caller decides whether it is final.
    [ "$status" -ne 2 ] || return 1
    [ "$status" -eq 0 ] || die "Failed to download checksum '${checksum_asset}'."
    muted "Checksum verification passed"
    return
  fi

  # An unverified archive is never installed. The main build drops its
  # checksum for a moment while it is republished, so that case returns 1 and
  # the caller fetches the release again; a versioned release never changes.
  if [ "$INSTALL_CHANNEL" = "main" ]; then
    warn "Main build release is missing checksum asset '${checksum_asset}'."
    return 1
  fi
  die "Release v${version} is missing checksum asset '${checksum_asset}'; refusing to install an unverified archive."
}

download_and_verify_release_archive() {
  local wait_seconds=10

  download_release_archive
  if verify_release_checksum; then
    return
  fi

  # The main build is republished in place after every merge, one asset at a
  # time (delete, then upload), so a download that spans a publish can pair an
  # archive and checksum from different builds. A publish settles within
  # seconds, so fetch the release once more after a short wait. Versioned
  # releases never change, so their mismatch is final.
  [ "$INSTALL_CHANNEL" = "main" ] || die "Checksum verification failed for '${archive}'."
  warn "Checksum mismatch; the main build was likely republished during the download. Downloading it again in ${wait_seconds}s."
  sleep "$wait_seconds"
  resolve_release_metadata
  select_archive_asset
  prepare_download
  start_release_downloads "$download_url" "$archive"
  download_release_archive
  verify_release_checksum || die "Checksum verification failed for '${archive}'."
}

extract_release_binary() {
  run_with_dots "Extracting OpenSRE" extract_archive "$archive_path" "$tmp_dir" \
    || die "Failed to extract '${archive}'."
  binary_path="$(
    run_with_dots "Locating ${BIN_NAME} binary" \
      get_binary_path_from_archive "$tmp_dir" "$BIN_NAME"
  )" || die "Failed to locate ${BIN_NAME} in '${archive}'."
}

install_release_binary() {
  local staged_path

  staged_path="$(run_with_dots "Installing OpenSRE" stage_binary "$binary_path")" \
    || die "Failed to install ${BIN_NAME} to '${INSTALL_DIR}'."
  if ! installed_version="$(
    run_with_dots "Found ${BIN_NAME} binary, verifying it runs" verify_staged_binary "$staged_path"
  )"; then
    discard_staged_binary "$staged_path"
    die "Failed to verify '${archive}'."
  fi
  activate_staged_binary "$staged_path" "${INSTALL_DIR}/${BIN_NAME}" \
    || die "Failed to install ${BIN_NAME} to '${INSTALL_DIR}'."
}

print_install_confirmation() {
  if [ "$installed_version" = "main" ]; then
    muted "OpenSRE main build installed successfully to ${INSTALL_DIR}/${BIN_NAME}"
  else
    muted "OpenSRE v${installed_version} installed successfully to ${INSTALL_DIR}/${BIN_NAME}"
  fi
}

auto_setup_enabled() {
  case "${OPENSRE_AUTO_LAUNCH:-}" in
    0|false|FALSE|no|NO|off|OFF)
      return 1
      ;;
    *)
      return 0
      ;;
  esac
}

launch_setup_after_install() {
  local binary_path="${INSTALL_DIR}/${BIN_NAME}"

  if ! auto_setup_enabled || [ ! -t 0 ] || [ ! -t 1 ]; then
    return 0
  fi
  if ! "$binary_path" setup; then
    warn "Setup exited before completion. Run '${BIN_NAME} setup' to retry."
  fi
}

record_install_analytics() {
  local binary_path="${INSTALL_DIR}/${BIN_NAME}"

  # ``unknown`` when no pre-install snapshot was taken: never crash under
  # ``set -u`` and never fabricate ``absent`` for an unobserved marker.
  OPENSRE_INSTALL_SOURCE="posix_installer" \
    OPENSRE_INSTALL_ORIGIN="${INSTALL_ORIGIN:-}" \
    OPENSRE_INSTALL_MARKER_STATE="${install_marker_state:-unknown}" \
    OPENSRE_INSTALL_CHANNEL="$INSTALL_CHANNEL" \
    OPENSRE_INSTALL_VERSION="$installed_version" \
    "$binary_path" --record-install >/dev/null 2>&1 || true
}

expand_home_prefix() {
  case "$1" in
    '~') printf '%s' "$HOME" ;;
    '~/'*) printf '%s' "$HOME/${1#\~/}" ;;
    *) printf '%s' "$1" ;;
  esac
}

trim_whitespace() {
  local value="$1"
  value="${value#"${value%%[![:space:]]*}"}"
  printf '%s' "${value%"${value##*[![:space:]]}"}"
}

resolve_install_marker_dir() {
  # Mirror the runtime's get_store_path(): an explicit wizard store path wins
  # and the marker lives beside it; otherwise OPENSRE_HOME, then ~/.opensre.
  local store_path state_dir
  store_path="$(trim_whitespace "${OPENSRE_WIZARD_STORE_PATH:-}")"
  if [ -n "$store_path" ]; then
    dirname "$(expand_home_prefix "$store_path")"
    return 0
  fi
  state_dir="$(trim_whitespace "${OPENSRE_HOME:-}")"
  [ -n "$state_dir" ] || state_dir="$HOME/.opensre"
  expand_home_prefix "$state_dir"
}

snapshot_install_marker() {
  local state_dir
  state_dir="$(resolve_install_marker_dir)"
  install_marker_state="unknown"
  if [ -e "$state_dir/installed" ]; then
    install_marker_state="present"
  elif { [ -d "$state_dir" ] && [ -x "$state_dir" ]; } || \
       { [ ! -e "$state_dir" ] && [ -x "$(dirname "$state_dir")" ]; }; then
    install_marker_state="absent"
  fi
}

finish_install() {
  record_install_analytics
  # After the analytics record, so that short run does not queue behind the
  # warm-up's signature validation.
  warm_first_launch "${INSTALL_DIR}/${BIN_NAME}"
  print_install_confirmation
  # gh first: ensure_on_path links a gh installed beside opensre too.
  ensure_github_cli
  ensure_on_path
  print_get_started
  launch_setup_after_install
}

main() {
  parse_args "$@"
  snapshot_install_marker
  require_prerequisites
  detect_platform
  resolve_install_dir
  create_temp_workspace
  start_github_cli_install
  prefetch_release_archive
  resolve_release_metadata
  select_archive_asset
  prepare_download
  download_and_verify_release_archive
  extract_release_binary
  install_release_binary
  finish_install
}

main "$@"
