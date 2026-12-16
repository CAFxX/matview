# Source this file, then call `docker_pull_retry IMAGE`.
#
# Bounded retries, so a transient registry or mirror outage (e.g. a 504 from
# auth.docker.io) does not fail a CI job: up to four attempts, sleeping 5, 15 and
# 45 seconds between them. Every failed attempt is printed; after the last one
# the call returns 1. Sourced (not executed) so that it calls whatever `docker`
# the caller sees, including the shell function scripts/presubmit.py defines to
# run the workflow steps locally.
#
# CI_RETRY_DELAYS overrides the backoff (space-separated seconds; the attempt
# count is one more than the number of delays). Tests set it to "0 0 0".
ci_retry() {
  _cr_delays=${CI_RETRY_DELAYS-"5 15 45"}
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
