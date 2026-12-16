#!/usr/bin/env bash
# Runs in the live release (`secrets.sh <env> reload`, ADR 0053): the app re-reads its secret
# without a deploy. The host's napses-secret-env (common/secret_env.sh; its contract version
# checked first) checks the secret against the release's secrets-manifest.json and rewrites .env
# from it (the older template: only the check, then build:env), pm2 reloads the
# app, then the health gate (common/health.sh). A failure after the check puts the previous
# files back and reloads pm2 on them. Each outcome is a secrets_reload event (common/events.sh;
# `outcome`, not `result`: a reload is not a deploy).
# shellcheck source-path=SCRIPTDIR/../common
set -Eeo pipefail

cd "$(pwd -P)"
set -a
# shellcheck disable=SC1091  # written by the deploy script
source .env.deploy set
set +a

lib=${NAPSES_DEPLOY_LIB:-$ROOT_DEPLOYMENT_DIR/$DEPLOY_SERVICE}
# shellcheck source=events.sh
. "$lib/events.sh"
# shellcheck source=health.sh
. "$lib/health.sh"
# shellcheck source=secret_env.sh
. "$lib/secret_env.sh"

export NVM_DIR="$HOME/.nvm"
# shellcheck disable=SC1091
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"
if command -v nvm &>/dev/null; then
  nvm use
fi

check_failed() {  # check_failed [<stage>]: nothing changed
  deploy_event secrets_reload outcome=failure stage="${1:-check}"
  echo "reload: nothing changed" >&2
  exit 1
}

secret_env_preflight || check_failed preflight
manifest=${SECRETS_MANIFEST:-$PWD/secrets-manifest.json}
if [[ ! -f tsconfig.json ]] && ! secret_env "$manifest" "${DEPLOY_SERVICE##*/}"; then
  check_failed
fi

files=(.env ".env.$APP_ENV")
backup=$(mktemp -d)
chmod 700 "$backup"
trap 'rm -rf "$backup"' EXIT
for f in "${files[@]}"; do
  if [[ -f $f ]]; then cp -p "$f" "$backup/"; fi
done

failed() {  # failed <stage>: the previous files back, pm2 reloaded on them
  trap - ERR
  set +e
  echo "reload: $1 failed: restoring the previous values" >&2
  for f in "${files[@]}"; do
    if [[ -f $backup/$f ]]; then cp -p "$backup/$f" "$f"; else rm -f "$f"; fi
  done
  pm2 startOrReload deploy.config.json
  deploy_event secrets_reload outcome=failure stage="$1" restored=true
  exit 1
}

if [[ -f tsconfig.json ]]; then  # fetched once: checked, then written to .env
  rc=0
  secret_env "$manifest" "${DEPLOY_SERVICE##*/}" .env || rc=$?
  if (( rc == 2 )); then check_failed; elif (( rc != 0 )); then failed load; fi
fi
trap 'failed load' ERR
if [[ ! -f tsconfig.json ]]; then  # Our older template
  npm run build:env
fi
trap 'failed reload' ERR
pm2 startOrReload deploy.config.json
trap - ERR

health=skipped
if [[ -n ${HEALTH_URL:-} ]]; then
  if health_wait "$HEALTH_URL"; then
    health=pass
  else
    failed health
  fi
fi
deploy_event secrets_reload outcome=success health="$health"
echo "reload: $DEPLOY_SERVICE reads the secret's current values (health: $health)"
