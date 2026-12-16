#!/usr/bin/env bash
# Runs in the new release directory (deploy-api.sh's step 5): node_modules from the
# lockfile-keyed store instead of npm ci (common/nm_store.sh), deploy events
# (common/events.sh), the secret checked against secrets-manifest.json, then written to .env
# by the host's napses-secret-env (common/secret_env.sh; its contract version checked in the
# preflight), a cluster-mode app's .nvmrc checked against pm2's Node (common/pm2_node.sh), the
# npm scripts it runs checked in package.json (common/npm_scripts.sh).
# shellcheck source-path=SCRIPTDIR/../common
set -Eeo pipefail

set -a
# shellcheck disable=SC1091  # written by the deploy script
source .env.deploy set
set +a

lib=${NAPSES_DEPLOY_LIB:-$ROOT_DEPLOYMENT_DIR/$DEPLOY_SERVICE}
# shellcheck source=events.sh
. "$lib/events.sh"
# shellcheck source=nm_store.sh
. "$lib/nm_store.sh"
# shellcheck source=secret_env.sh
. "$lib/secret_env.sh"
# shellcheck source=pm2_node.sh
. "$lib/pm2_node.sh"
# shellcheck source=npm_scripts.sh
. "$lib/npm_scripts.sh"

deploy_started
# before nvm use (pm2's Node) and before the install and migrations; npm_scripts_required
# lists the npm runs below, branch by branch
if ! pm2_cluster_node_check "$DEPLOYMENT_DIR/deploy.config.json" "$DEPLOYMENT_DIR/.nvmrc" \
   || ! npm_scripts_check "$DEPLOYMENT_DIR" \
   || { [[ -f $DEPLOYMENT_DIR/tsconfig.json ]] && ! secret_env_preflight; }; then
  deploy_finished failure stage=preflight
  exit 1
fi
trap 'deploy_finished failure stage=init' ERR

export NVM_DIR="$HOME/.nvm"
# shellcheck disable=SC1091
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"
if command -v nvm &>/dev/null; then
  nvm use
fi

nm_store_install "$DEPLOYMENT_DIR" "$PROJECT_NAME"

echo "build env"
if [[ -f "$DEPLOYMENT_DIR/tsconfig.json" ]]; then
  secret_env "${SECRETS_MANIFEST:-$DEPLOYMENT_DIR/secrets-manifest.json}" "${DEPLOY_SERVICE##*/}" "$DEPLOYMENT_DIR/.env"
  echo "Running migration scripts"
  npm run migration:run --env="$APP_ENV"
  npm run migration:seed --env="$APP_ENV"
else  # Our older template
  npm run build:env
  echo "Running migration scripts"
  npm run db:migrate --env="$APP_ENV"
  npm run db:seed:all --env="$APP_ENV"
fi
