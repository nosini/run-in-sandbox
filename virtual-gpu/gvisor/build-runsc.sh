#!/bin/bash
# Build the runsc components used by gvisor-venus-check.py in a new directory.
# Needs Go 1.27.4 or newer, gcc, Python 3 and patch on x86-64 Linux.
set -euo pipefail
if [[ $# != 1 || $(uname -sm) != "Linux x86_64" ]]; then
    echo "Usage on x86-64 Linux: $0 NEW_DIRECTORY" >&2
    exit 2
fi
here=$(dirname "$(realpath "$0")")
mkdir -m 700 -- "$1"
out=$(realpath "$1")
work=$(mktemp -d "$out/build.XXXXXX")
trap 'chmod -R u+w "$work"; rm -rf -- "$work"' EXIT
cd "$work"
export CGO_ENABLED=0 GOWORK=off GOTOOLCHAIN=local
# The upstream go branch contains generated sources. The regular release
# tree needs Bazel to produce them.
version=v0.0.0-20261225203319-07529b78c8cb
go mod download -json "gvisor.dev/gvisor@$version" >module.json || { cat module.json >&2; exit 1; }
source_dir=$(python3 -I - <<'PY'
import json
with open("module.json") as f:
    module = json.load(f)
if module["Sum"] != "h1:GT9Apws3Kja87jmQE3KCz88II9cpWzlCN2m7UlGAL24=":
    raise SystemExit("Unexpected gVisor source checksum")
print(module["Dir"])
PY
)
cp -R "$source_dir" src
chmod -R u+w src
cd src
for name in venus-dmabuf safecopy-send user-files fault-details; do
    patch -p1 --batch --fuzz=0 < "$here/$name.patch"
done
mkdir "$out/gvisor-bin"
helper() {
    cc -O2 -Wl,-z,noexecstack -nostdlib -static -ffreestanding -fno-stack-protector \
        -o "$out/gvisor-bin/$2" "runsc/$1/$1.c"
}
helper prewarmer gvisor-sentry-prewarmer
helper procumounter gvisor-proc-umounter
helper fdparking runsc-fd-parking
ldflags="-X gvisor.dev/gvisor/runsc/version.version=venus-dmabuf-$version"
go build -trimpath -mod=readonly -ldflags "$ldflags" -o "$out/gvisor-bin/gvisor_sentry" ./runsc/cmd/sentry
go build -trimpath -mod=readonly -ldflags "$ldflags" -o "$out/runsc" ./runsc
"$out/runsc" --version
