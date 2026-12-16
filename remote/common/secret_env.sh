# shellcheck shell=bash
# A release's .env from its secret, through the host's napses-secret-env (the server template's
# ADR 0141: installed by its roles_anywhere_app on every host with apps). The tool fetches the
# secret once (AWS_SM_SECRET_ID, with the host's AWS profile), checks it against the release's
# secrets-manifest.json (keys in the service's list missing from the secret fail; keys beyond it,
# a service without a list or no manifest only warn), and writes .env mode 0600, replaced whole,
# each value in a form dotenv 16 reads back unchanged; it never prints a value. The kit keeps no
# copy of the fetch, the check or the write: a fix reaches every project on a host with one apply.
#
#   secret_env_preflight                          fails unless the host's tool has the contract
#                                                 version this kit was written for, naming both
#   secret_env <manifest> <service> [<env file>]  the check, and with <env file> the write; the
#                                                 tool's exit code: 2 the fetch or the check
#                                                 failed, 1 the write failed (nothing written)

SECRET_ENV_CONTRACT=1

secret_env_preflight() {
  local have
  if ! command -v napses-secret-env >/dev/null; then
    echo "secrets: napses-secret-env is not on this host; this kit needs contract $SECRET_ENV_CONTRACT" \
         "(the host's roles_anywhere_app installs it)" >&2
    return 1
  fi
  have=$(napses-secret-env --version 2>/dev/null) || have=unknown
  if [[ $have != "$SECRET_ENV_CONTRACT" ]]; then
    echo "secrets: napses-secret-env on this host has contract $have; this kit needs contract $SECRET_ENV_CONTRACT" \
         "(apply the host's roles_anywhere_app, or update the project's scripts/ to a kit for $have)" >&2
    return 1
  fi
}

secret_env() {
  local manifest=$1 service=$2 out=${3:-}
  local -a args=(--manifest "$manifest" --service "$service")
  if [[ -z ${AWS_SM_SECRET_ID:-} ]]; then
    echo "secrets: AWS_SM_SECRET_ID is not set (scripts/env/.env.<env>)" >&2
    return 2
  fi
  [[ -n $out ]] && args+=(--out "$out")
  napses-secret-env --secret-id "$AWS_SM_SECRET_ID" "${args[@]}"
}
