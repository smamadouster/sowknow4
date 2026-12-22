#!/bin/sh
# Root-start entrypoint for sowknow-redis.
#
# The host stages /run/secrets/redis_password and /run/secrets/redis.conf as
# root:root 0600. This wrapper validates both, copies the config into a
# private tmpfs directory owned by the redis user (uid 999 / gid 1000), sets
# the runtime config to mode 0600, then drops privileges with setpriv before
# exec'ing redis-server as PID 1. No credential is ever placed in argv or
# exported to the environment.
set -eu

REDIS_UID=999
REDIS_GID=1000
SECRET_PASSWORD=/run/secrets/redis_password
SECRET_CONFIG=/run/secrets/redis.conf
RUNTIME_DIR=/run/sowknow-redis
RUNTIME_CONFIG="$RUNTIME_DIR/redis.conf"

fail() {
    echo "redis-entrypoint: $*" >&2
    exit 1
}

[ "$(id -u)" = "0" ] || fail "must start as root"
[ "$#" -eq 0 ] || fail "unexpected command arguments"

check_secret_file() {
    host_file=$1
    if [ -L "$host_file" ]; then
        fail "secret path must not be a symlink: $host_file"
    fi
    [ -f "$host_file" ] || fail "missing secret file: $host_file"
    [ -r "$host_file" ] || fail "secret file not readable: $host_file"
    metadata=$(stat -c '%u %a' "$host_file") ||
        fail "cannot stat secret file: $host_file"
    set -- $metadata
    [ "$#" -eq 2 ] || fail "cannot parse stat metadata: $host_file"
    [ "$1" = "0" ] || fail "secret file must be root-owned: $host_file"
    [ "$2" = "600" ] || fail "secret file must be mode 0600: $host_file"
}

check_requirepass() {
    [ -s "$SECRET_CONFIG" ] || fail "redis config file is empty"
    if grep -Eiq '^[[:space:]]*requirepass[[:space:]]*$' "$SECRET_CONFIG"; then
        fail "redis config has empty requirepass directive"
    fi
    grep -Eiq '^[[:space:]]*requirepass[[:space:]]+[^[:space:]]' "$SECRET_CONFIG" ||
        fail "redis config missing non-empty requirepass directive"

    # Validate every requirepass value after unquoting and trimming. A
    # quoted-empty or whitespace-only value is still an empty credential.
    if ! sed -n 's/^[[:space:]]*requirepass[[:space:]]*//p' "$SECRET_CONFIG" |
        while IFS= read -r requirepass_value; do
            requirepass_value=$(
                printf '%s' "$requirepass_value" |
                    sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
            )
            case $requirepass_value in
                \"*\")
                    requirepass_value=${requirepass_value#\"}
                    requirepass_value=${requirepass_value%\"}
                    ;;
                \'*\')
                    requirepass_value=${requirepass_value#\'}
                    requirepass_value=${requirepass_value%\'}
                    ;;
            esac
            requirepass_value=$(
                printf '%s' "$requirepass_value" |
                    sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
            )
            [ -n "$requirepass_value" ] || exit 1
        done
    then
        fail "redis config missing non-empty requirepass directive"
    fi
}

check_secret_file "$SECRET_PASSWORD"
check_secret_file "$SECRET_CONFIG"
check_requirepass

[ -s "$SECRET_PASSWORD" ] || fail "redis password file is empty"
[ -d "$RUNTIME_DIR" ] || fail "runtime tmpfs directory missing: $RUNTIME_DIR"

chown "$REDIS_UID:$REDIS_GID" "$RUNTIME_DIR"
chmod 0700 "$RUNTIME_DIR"

umask 077
cp "$SECRET_CONFIG" "$RUNTIME_CONFIG"
chown "$REDIS_UID:$REDIS_GID" "$RUNTIME_CONFIG"
chmod 0600 "$RUNTIME_CONFIG"

exec setpriv --reuid="$REDIS_UID" --regid="$REDIS_GID" --clear-groups \
    redis-server "$RUNTIME_CONFIG"
