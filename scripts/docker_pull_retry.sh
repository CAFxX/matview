# Source this file, then call `docker_pull_retry IMAGE`.
#
# `docker pull` with retries, so a transient Docker Hub or registry-auth outage
# (e.g. a 504 from auth.docker.io) does not fail a CI job. It makes up to four
# attempts, sleeping 5, 15 and 45 seconds between them, and prints every failed
# attempt; the last failure is returned unchanged. Sourced (not executed) so
# that it calls whatever `docker` the caller sees, including the shell function
# scripts/presubmit.py defines to run the workflow steps locally.
#
# DOCKER_PULL_RETRY_DELAYS overrides the backoff (space-separated seconds; the
# attempt count is one more than the number of delays). Tests set it to "0 0 0".
docker_pull_retry() {
  _dpr_image=$1
  _dpr_delays=${DOCKER_PULL_RETRY_DELAYS-"5 15 45"}
  _dpr_attempt=1
  until docker pull "$_dpr_image"; do
    if [ -z "$_dpr_delays" ]; then
      echo "docker pull $_dpr_image failed on attempt $_dpr_attempt; giving up" >&2
      return 1
    fi
    _dpr_delay=${_dpr_delays%% *}
    echo "docker pull $_dpr_image failed on attempt $_dpr_attempt; retrying in ${_dpr_delay}s" >&2
    sleep "$_dpr_delay"
    _dpr_delays=${_dpr_delays#"$_dpr_delay"}
    _dpr_delays=${_dpr_delays# }
    _dpr_attempt=$((_dpr_attempt + 1))
  done
}
