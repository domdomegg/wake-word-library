#!/usr/bin/env bash
# Builds the Voice PE firmware from pinned sources, plus the source archive that
# has to be published next to it. The same inputs give the same firmware.
#
#   firmware/build.sh [output folder]
#
# It also writes firmware.json, which tells the integration what to install, and
# manifest.json, which tells devices about updates. Copy them over the ones in
# this repository when the firmware changes.
#
# Needs git, uv and about 5 GB of disk. Takes 10 to 20 minutes.
set -euo pipefail

VERSION=26.12.0-ww3
RELEASE=v1.0.0 # the GitHub release these files will be attached to
VOICE_PE=26.12.0 VOICE_PE_COMMIT=2d48808b3a5b3be0a236998ca8b5c10830a69d0b
ESPHOME=2026.12.2 ESPHOME_COMMIT=95e8e79b832f97cf3843e61dffa91364f1a465a0
BUILD_TIME=1798100000 # stands in for the clock, which would change the file

here=$(cd "$(dirname "$0")" && pwd)
out=${1:-$here/dist}
work=$(mktemp -d "${TMPDIR:-/tmp}/voice-pe.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir -p "$out"
out=$(cd "$out" && pwd)

fetch() { # repository tag commit folder
  git -c advice.detachedHead=false clone -q --depth 1 -b "$2" "https://github.com/$1" "$work/$4"
  [ "$(git -C "$work/$4" rev-parse HEAD)" = "$3" ] || { echo "$1 $2 has moved"; exit 1; }
  rm -rf "$work/$4/.git"
}
fetch esphome/home-assistant-voice-pe $VOICE_PE $VOICE_PE_COMMIT official
fetch esphome/esphome $ESPHOME $ESPHOME_COMMIT esphome
(cd "$work/esphome" && patch -s -p1 <"$here/runtime-wake-words.patch")

mkdir "$work/components"
for name in api micro_wake_word voice_assistant; do
  cp -R "$work/esphome/esphome/components/$name" "$work/components/"
  # The copy people add to their own firmware has to stay the same
  diff -r -x __pycache__ "$work/components/$name" "$here/../components/$name"
done
# The official file takes its sounds and one component from a moving branch
yaml=$work/official/home-assistant-voice.yaml
python3 - "$yaml" "$VOICE_PE" <<'PY'
import re, sys
path, tag = sys.argv[1:]
text = open(path).read()
text = text.replace("/home-assistant-voice-pe/raw/dev/", f"/home-assistant-voice-pe/raw/{tag}/")
text, count = re.subn(r"\nexternal_components:\n(?:[ ].*\n)+", "\n", text)
assert count == 1 and "/raw/dev/" not in text and "ref: dev" not in text
open(path, "w").write(text)
PY
cp "$here/voice-pe.yaml" "$here/build.sh" "$here/runtime-wake-words.patch" "$here/NOTICES.md" "$work/"

cd "$work"
TZ=UTC PYTHONHASHSEED=0 uvx --python 3.14 --from "esphome==$ESPHOME" python - "$BUILD_TIME" <<'PY'
import sys, time, types
import esphome.writer
from esphome.__main__ import run_esphome

now = int(sys.argv[1])
esphome.writer.time = types.SimpleNamespace(
    time=lambda: now, strftime=time.strftime, localtime=time.gmtime
)
sys.exit(run_esphome(["esphome", "compile", "voice-pe.yaml"]))
PY

name=voice-pe-$VERSION
build=.esphome/build/home-assistant-voice
cp "$build/build/firmware.ota.bin" "$out/$name.ota.bin"
cp "$build/build/firmware.factory.bin" "$out/$name.factory.bin"
cp "$build/dependencies.lock" . && cp -R "$build/managed_components" .
COPYFILE_DISABLE=1 tar -czf "$out/$name-source.tar.gz" official esphome components managed_components \
  dependencies.lock voice-pe.yaml build.sh runtime-wake-words.patch NOTICES.md
(cd "$out" && shasum -a 256 "$name".*.bin "$name-source.tar.gz" | tee "$name.sha256")
python3 - "$out" "$name.ota.bin" "$VERSION" "$RELEASE" <<'PY'
import hashlib, json, pathlib, sys
out, file, version, release = pathlib.Path(sys.argv[1]), *sys.argv[2:]
data = (out / file).read_bytes()
repository = "https://github.com/domdomegg/wake-word-library/releases"
url, sha256 = f"{repository}/download/{release}/{file}", hashlib.sha256(data).hexdigest()

def write(name, content):
    (out / name).write_text(json.dumps(content, indent=2) + "\n")

write("firmware.json", {"version": version, "url": url, "sha256": sha256})
ota = {
    "path": url,
    "md5": hashlib.md5(data).hexdigest(),
    "sha256": sha256,
    "release_url": f"{repository}/tag/{release}",
}
write("manifest.json", {
    "name": "Voice PE with downloadable wake words",
    "version": version,
    "builds": [{"chipFamily": "ESP32-S3", "ota": ota}],
})
PY
