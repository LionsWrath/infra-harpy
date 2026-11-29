#!/bin/bash

check_container_vpn () {
    CHECK=$(docker exec $1 curl -s https://am.i.mullvad.net/connected)

    if [[ $CHECK == *"You are not connected to Mullvad."* ]]; then
        echo "false"
    else
        echo "true"
    fi
}

stop_all_secured_containers () {
    for i in "${arr[@]}"
    do
        docker stop $i
    done
}

###########################################################################
# Containers routed through the wireguard container, per host.
# flaresolverr and prowlarr are not routed.
###########################################################################
case "$(hostname -s)" in
    oichi)
        declare -a arr=(
            "qbittorrent"
            "sonarr"
            "radarr"
            "bazarr"
        )
        ;;
    harpy-ichi|hichi)
        declare -a arr=(
            "searxng"
        )
        ;;
    *)
        declare -a arr=()
        ;;
esac
