#!/usr/bin/env bash
set -e
# 1. generate scripts & update scripts for remote
# 2. Make sure the remote directory structure is present
# 3. sync main code
# 4. sync the generated files
# 5. run remote init
# 6. run remote start
# 7. update remote history log
# 8. clean up older deployments
# 9. Update deployment logs
# 10. Cleanup

# Config
source "$SCRIPT_DIR/incl.sh"
deployment_path="/$DEPLOY_SERVICE/releases/$GIT_COMMIT"

log "$(basename $PROJECT_DIR) $APP_ENV $GIT_COMMIT $DEPLOY_SERVICE $DEPLOY_SERVICE_TYPE"

check_project_type "$DEPLOY_SERVICE"
export PROJECT_TYPE

# 1. generate scripts & update scripts for remote
log "Generating $DEPLOY_SERVICE deploy config"
# .env.deploy holds the env file's secrets: removed however the deploy ends, so a failed
# deploy never leaves it in the working tree
trap 'rm -f "$SCRIPT_DIR/remote/current/deploy.config.json" "$SCRIPT_DIR/remote/current/.env.deploy"' EXIT
generate_pm2_start_json $DEPLOY_SERVICE "deploy.config.json"
cp "$SCRIPT_DIR/env/.env.$APP_ENV" "/$SCRIPT_DIR/remote/current/.env.deploy" 
$SCRIPT_DIR/lib/dotenv --file "/$SCRIPT_DIR/remote/current/.env.deploy" set GIT_COMMIT="$GIT_COMMIT"
$SCRIPT_DIR/lib/dotenv --file "/$SCRIPT_DIR/remote/current/.env.deploy" set DEPLOY_SERVICE_TYPE="$DEPLOY_SERVICE_TYPE"
$SCRIPT_DIR/lib/dotenv --file "/$SCRIPT_DIR/remote/current/.env.deploy" set ROOT_DEPLOYMENT_DIR="$ROOT_DEPLOYMENT_DIR"
$SCRIPT_DIR/lib/dotenv --file "/$SCRIPT_DIR/remote/current/.env.deploy" set DEPLOYMENT_DIR="$DEPLOYMENT_DIR"
$SCRIPT_DIR/lib/dotenv --file "/$SCRIPT_DIR/remote/current/.env.deploy" set DEPLOY_SERVICE="$DEPLOY_SERVICE"
set_deploy_metadata "/$SCRIPT_DIR/remote/current/.env.deploy"

export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"
if command -v nvm &> /dev/null
then
  nvm use
fi

# 1. Prepare for build
local_dir=$(jq -c -r --arg se "$DEPLOY_SERVICE" '.services[] | select(.name == $se) | if .location != null then .location else .name end' $PROJECT_DIR/services.json)
cd "$PROJECT_DIR/$local_dir"

# every npm script init_api.sh will run is in package.json, before the build and the first
# sync: a missing seeder would otherwise fail on the host after the migrations had run
source "$SCRIPT_DIR/remote/common/npm_scripts.sh"
npm_scripts_check .

rm -rf build
rm -rf node_modules/ --force
npm ci --include=dev
npm run build

## Start of loop
if [[ -n $AWS_EC2_TARGET_GROUP_ARN ]]; then
    arg='instance'
    if [ $REMOTE_TYPE != "ec2_instance_connect" ]; then
        arg="ip"
    fi
    servers=( $("$SCRIPT_DIR/get-instance-4-target-group.sh" $arg ) )
else
    servers=( $SERVER_NAME )
fi

for host in "${servers[@]}"
do
    if [ $REMOTE_TYPE == "ec2_instance_connect" ]; then
        export INSTANCE_ID=$host
        host_type="private"
    else
        export SERVER_NAME=$host
        host_type="public"
    fi

    log "Deploying $DEPLOY_SERVICE_TYPE:$DEPLOY_SERVICE on $host ($host_type)"
    refuse_live_release "$deployment_path"

    # 2. Make sure the remote directory structure is present
    log "Making sure following dir is present: $DEPLOYMENT_DIR "
    sync_remote_folder_structure "$DEPLOYMENT_DIR"

    # 3. sync main code
    log "##### Starting $DEPLOY_SERVICE deployment #####"
    log "Syncing $DEPLOY_SERVICE"
    local_dir=$(jq -c -r --arg se "$DEPLOY_SERVICE" '.services[] | select(.name == $se) | if .location != null then .location else .name end' $PROJECT_DIR/services.json)
    sync "/$local_dir/build" "$deployment_path" \
    --exclude node_modules --exclude test --exclude logs \
    --exclude deployment-scripts --exclude postman --exclude .vscode \
    --exclude codeAnalysis --exclude .nyc_output \
    --exclude elasticmq --exclude volume
    # --exclude-from=ignore-list

    sync "/$local_dir/package*.json" "$deployment_path/"
    sync "/$local_dir/.nvmrc" "$deployment_path/"
    sync "/$local_dir/tsconfig*.json" "$deployment_path/"
    # 4. sync the generated files
    sync "/scripts/remote/current/init_api.sh" "$deployment_path/"
    sync "/scripts/remote/current/start_service.sh" "$deployment_path/"
    sync "/scripts/remote/current/.env.deploy" "$deployment_path/"
    sync "/scripts/remote/current/deploy.config.json" "$deployment_path/"
    # the secret is checked against it before the deploy writes .env (remote/common/secret_env.sh, the host's napses-secret-env)
    if [[ -f "$SCRIPT_DIR/secrets-manifest.json" ]]; then
        sync "/scripts/secrets-manifest.json" "$deployment_path/"
    fi

    # sync files to the root_deployment_dir
    sync "/scripts/remote/common/*" "/$DEPLOY_SERVICE/"

    # 5. run remote init
    log "init $DEPLOY_SERVICE"
    run_remote "$deployment_path" "init_api.sh"
    # 6. run remote start
    log "start $DEPLOY_SERVICE"
    run_remote "$deployment_path" "start_service.sh"

    # 7. update remote history log
    log "Logging current build to deployment history"
    run_remote "/$DEPLOY_SERVICE" "log_to_deployment_history.sh $GIT_COMMIT"
    # 8. clean up older deployments
    log "Cleaning up old deployments"
    run_remote "/$DEPLOY_SERVICE" "clean_up_old_deployment.sh"

done
## End of loop

log "##### Deployment Completed for $APP_ENV - $DEPLOY_SERVICE #####"
# 9. Update deployment logs
# TODO: Push Deployment Success event

# 10. Cleanup
# (the EXIT trap removes deploy.config.json and .env.deploy)
# git checkout $SCRIPT_DIR/remote/current
