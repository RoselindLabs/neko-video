#!/usr/bin/env bash
# Run the synthetic decode with the matrix Python and a system ffmpeg/ffprobe pair.
set -euo pipefail
python_bin=$(command -v python)
export PATH=/usr/bin:/bin

media_dir=/usr/bin
for dir in /usr/bin /usr/local/bin; do
    if [[ -x $dir/ffmpeg && -x $dir/ffprobe ]]; then
        media_dir=$dir
        break
    fi
done

if [[ ! -x $media_dir/ffmpeg || ! -x $media_dir/ffprobe ]]; then
    # A runner's regional mirror can stall for minutes on individual packages.
    # Use the running Ubuntu suite and keyring, without rewriting the image's sources.
    source /etc/os-release
    list=$(mktemp --suffix=.list)
    trap 'rm -f "$list"' EXIT
    apt=(sudo -n apt-get -o "Dir::Etc::sourcelist=$list" -o Dir::Etc::sourceparts=-
         -o Acquire::ForceIPv4=true -o Acquire::Retries=2 -o Acquire::https::Timeout=20
         -o Acquire::Languages=none -o APT::Update::Error-Mode=any)
    install=(install --yes --no-install-recommends ffmpeg)
    for mirror in https://mirrors.edge.kernel.org/ubuntu https://archive.ubuntu.com/ubuntu; do
        for suite in "$VERSION_CODENAME" "$VERSION_CODENAME-updates" "$VERSION_CODENAME-security"; do
            echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] $mirror $suite main universe"
        done > "$list"
        # Retry only downloads; never interrupt dpkg then retry a partial installation.
        if timeout -k 5s 90s "${apt[@]}" update &&
           timeout -k 5s 4m "${apt[@]}" --download-only "${install[@]}"; then
            timeout -k 5s 2m "${apt[@]}" --no-download "${install[@]}"
            break
        fi
    done
fi

export PATH="$media_dir:$PATH"
"$media_dir/ffmpeg" -version
"$media_dir/ffprobe" -version
timeout 45s "$python_bin" scripts/check_video_binary.py
