#!/usr/bin/env bash

export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

if [ -z "$AGNOS_VERSION" ]; then
  export AGNOS_VERSION="20.8"
fi

export STAGING_ROOT="/data/safe_staging"

# civic-nidec-eps: always a 2016 Civic with modified EPS firmware, skip fingerprinting
export FINGERPRINT="HONDA_CIVIC"

# The updater of this fork's earlier versions doesn't download LFS files, it leaves small pointers. It does source this file in the
# new checkout before installing it, and the launch script sources it too, so get the files here. Nothing may be printed.
OP_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null && pwd )"
function lfs_missing {
  head -qc 60 "$OP_DIR/openpilot/common/hardware/comma/updater" "$OP_DIR"/openpilot/selfdrive/modeld/models/*.onnx 2> /dev/null | grep -aq git-lfs
}
if [ -f /AGNOS ] && lfs_missing; then
  "$OP_DIR/tools/lfs.sh" pull > /tmp/lfs_pull.log 2>&1
  # sourced by the updater: fail, so it tries again later instead of installing this
  if lfs_missing && [ -z "${BASH_SOURCE[1]}" ]; then
    exit 1
  fi
fi
