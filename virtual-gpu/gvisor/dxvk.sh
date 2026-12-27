#!/bin/sh
# Runs inside the Sentry. Initialise a fresh 64-bit prefix on its tmpfs.
set -eu
wine cmd /c ver
cp --remove-destination /dxvk/d3d11.dll /dxvk/dxgi.dll "$WINEPREFIX/drive_c/windows/system32/"
export WINEDLLOVERRIDES="$WINEDLLOVERRIDES;d3d11,dxgi=n"
# FIFO can stall after the first frame with the X11 copy path.
export DXVK_CONFIG='dxgi.syncInterval = 0; dxgi.maxFrameRate = 60'
export VN_PERF=no_async_present
exec wine "$@"
