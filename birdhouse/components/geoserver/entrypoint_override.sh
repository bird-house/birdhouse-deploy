#!/bin/bash -x

# https://github.com/kartoza/docker-geoserver/issues/760#issuecomment-7657059156
mkdir -p "$SCRIPTS_LOCKFILE_DIR"
mkdir -p "/settings"

# Set lockfile for existing data
# "/opt/geoserver/data_dir" from birdhouse/components/geoserver/docker-compose-extra.yml
if [ -f /opt/geoserver/data_dir/security/usergroup/default/users.xml ]; then
    touch "$SCRIPTS_LOCKFILE_DIR/.security.lock"
    # Back-compat with older images, if override image in env.local.
    # https://github.com/kartoza/docker-geoserver/issues/760#issuecomment-5900326234
    touch "/settings/.security.lock"
fi

export GS_VERSION_COMMUNITY=3.0.4

# Chain with existing entrypoint
/bin/bash /scripts/entrypoint.sh "$@"
