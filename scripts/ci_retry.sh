# Source this file, then call `docker_pull_retry IMAGE` or `apt_install PKG...`.
#
# Bounded retries, so a transient registry or mirror outage (e.g. a 504 or an auth
# error from auth.docker.io, which lasted several minutes on 2026-12-16) does not
# fail a CI job: up to six attempts, sleeping 5, 15, 45, 120 and 240 seconds
# between them (about 7 minutes in all). Every failed attempt is printed; after the
# last one the call returns 1. Sourced (not executed) so that it calls whatever
# `docker` and `sudo` the caller sees, including the shell functions
# scripts/presubmit.py defines to run the workflow steps locally.
#
# CI_RETRY_DELAYS overrides the backoff (space-separated seconds; the attempt
# count is one more than the number of delays). Tests set it to "0 0 0".
ci_retry() {
  _cr_delays=${CI_RETRY_DELAYS-"5 15 45 120 240"}
  _cr_attempt=1
  until "$@"; do
    if [ -z "$_cr_delays" ]; then
      echo "$* failed on attempt $_cr_attempt; giving up" >&2
      return 1
    fi
    _cr_delay=${_cr_delays%% *}
    echo "$* failed on attempt $_cr_attempt; retrying in ${_cr_delay}s" >&2
    sleep "$_cr_delay"
    _cr_delays=${_cr_delays#"$_cr_delay"}
    _cr_delays=${_cr_delays# }
    _cr_attempt=$((_cr_attempt + 1))
  done
}

docker_pull_retry() {
  ci_retry docker pull "$1"
}

# `apt-get update` and `install`, reading only the Ubuntu archive. GitHub runners
# ship third-party sources (packages.microsoft.com and others) that we do not use
# and whose outage (e.g. a 403) makes `apt-get update` fail. Ubuntu 24.04+ lists
# its archive in the deb822 file sources.list.d/ubuntu.sources, older releases in
# sources.list. APT_ETC overrides /etc/apt (tests).
apt_install() {
  _ai_list=${APT_ETC-/etc/apt}/sources.list.d/ubuntu.sources
  [ -f "$_ai_list" ] || _ai_list=${APT_ETC-/etc/apt}/sources.list
  if [ ! -f "$_ai_list" ]; then
    echo "apt_install: no Ubuntu source list under ${APT_ETC-/etc/apt}" >&2
    return 1
  fi
  ci_retry _apt_update_install "$_ai_list" "$@"
}

_apt_update_install() {  # source-list package...
  _au_list="Dir::Etc::SourceList=$1"
  shift
  sudo apt-get -o "$_au_list" -o Dir::Etc::SourceParts=- update &&
    sudo apt-get -o "$_au_list" -o Dir::Etc::SourceParts=- install -y "$@"
}
