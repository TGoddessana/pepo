#!/bin/zsh
# Download an official orca macOS build into bench/app (git-ignored). Needs the gh CLI.
# usage: fetch_orca.sh [version]   (default v1.4.304, the release nearest the pinned 19f0a42)
set -eu
B=${0:A:h}
V=${1:-v1.4.304}
ARCH=$([ "$(uname -m)" = arm64 ] && echo "-arm64" || echo "")
mkdir -p $B/dl $B/app
gh release download $V -R stablyai/orca -p "Orca-${V#v}${ARCH}-mac.zip" -D $B/dl --clobber
rm -rf $B/app/Orca.app
ditto -x -k $B/dl/Orca-${V#v}${ARCH}-mac.zip $B/app
codesign -dv $B/app/Orca.app 2>&1 | grep TeamIdentifier
du -sh $B/app/Orca.app
