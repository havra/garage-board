#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ANDROID="$ROOT/android"
OUT="$ROOT/dist"
SDK="${ANDROID_HOME:-/home/box/android-sdk}"
JAVA_HOME="${JAVA_HOME:-/home/box/jdk}"
export JAVA_HOME PATH="$JAVA_HOME/bin:$PATH"
BT="$SDK/build-tools/34.0.0"
AJAR="$SDK/platforms/android-30/android.jar"
BUILD="$ROOT/build/apk"
KEYSTORE="$ANDROID/garage-board.jks"
KEYALIAS="garageboard"
# Password file is 0600 and never printed.
PFILE="$ANDROID/.keystore-pass"

mkdir -p "$OUT" "$BUILD/gen" "$BUILD/classes" "$BUILD/obj" "$BUILD/dex"

if [[ ! -f "$KEYSTORE" ]]; then
  umask 077
  python3 - <<PY
import secrets, pathlib
p = pathlib.Path("$PFILE")
if not p.exists():
    pw = secrets.token_urlsafe(24)
    # apksigner reads one line per --ks-pass/--key-pass from the same file
    p.write_text(pw + "\n" + pw + "\n")
    p.chmod(0o600)
PY
  keytool -genkeypair -v \
    -keystore "$KEYSTORE" \
    -storetype PKCS12 \
    -alias "$KEYALIAS" \
    -keyalg RSA -keysize 2048 -validity 3650 \
    -storepass:file "$PFILE" -keypass:file "$PFILE" \
    -dname "CN=Garage Board, OU=Example, O=Example, L=Home, ST=CA, C=US" >/tmp/garage-board-keytool.log 2>&1
  chmod 600 "$KEYSTORE"
fi

# Compile resources
mkdir -p "$BUILD/res-compiled" "$BUILD/gen"
"$BT/aapt2" compile --dir "$ANDROID/res" -o "$BUILD/res-compiled/res.zip"
"$BT/aapt2" link \
  -o "$BUILD/unsigned-unaligned.apk" \
  -I "$AJAR" \
  --manifest "$ANDROID/AndroidManifest.xml" \
  --java "$BUILD/gen" \
  --auto-add-overlay \
  "$BUILD/res-compiled/res.zip"

# Java
find "$ANDROID/src" "$BUILD/gen" -name '*.java' > "$BUILD/sources.list"
javac --release 8 -cp "$AJAR" -d "$BUILD/classes" @"$BUILD/sources.list"

# Dex
"$BT/d8" --min-api 21 --lib "$AJAR" --output "$BUILD/dex" $(find "$BUILD/classes" -name '*.class')
# Add classes.dex into apk (aapt2 apk is a zip)
cp "$BUILD/unsigned-unaligned.apk" "$BUILD/withdex.apk"
# Ensure the dex is at the root of the apk
python3 - <<PY
import zipfile, shutil, os
src = "$BUILD/withdex.apk"
dex = "$BUILD/dex/classes.dex"
tmp = src + ".tmp"
# zipfile append may store extra attrs; use a clean copy
with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(tmp, "w") as zout:
    for item in zin.infolist():
        if item.filename == "classes.dex":
            continue
        zout.writestr(item, zin.read(item.filename))
    zout.write(dex, "classes.dex")
os.replace(tmp, src)
PY

"$BT/zipalign" -f -p 4 "$BUILD/withdex.apk" "$BUILD/aligned.apk"
"$BT/apksigner" sign \
  --ks "$KEYSTORE" \
  --ks-key-alias "$KEYALIAS" \
  --ks-pass file:"$PFILE" \
  --key-pass file:"$PFILE" \
  --out "$OUT/garage-board.apk" \
  "$BUILD/aligned.apk"
"$BT/apksigner" verify --verbose "$OUT/garage-board.apk" >/tmp/garage-board-verify.log
python3 - <<PY
import os, pathlib
apk = pathlib.Path("$OUT/garage-board.apk")
print(f"APK {apk} bytes={apk.stat().st_size}")
PY
