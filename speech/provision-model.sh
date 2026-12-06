#!/bin/sh
# Provision the Advanced Speech Verification model (v1.4.1) into a directory.
#
#   speech/provision-model.sh DIRECTORY [--from FILE]
#
# Downloads ggml-base.bin (whisper.cpp's conversion of OpenAI Whisper "base",
# multilingual, F16) from the ggerganov/whisper.cpp Hugging Face repository at
# a pinned revision, or copies an already downloaded FILE (--from), and
# verifies the size, the full SHA-256 (the repository's Git LFS object ID)
# and the SHA-1 published in whisper.cpp's models/README.md before it is
# moved into place, read-only. Nothing is replaced if any check fails.
# Run it once, by hand; the application and the speech worker never download.
set -eu

REVISION=5359861c739e955e79d9a303bcbc70fb988958b1
NAME=ggml-base.bin
URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/${REVISION}/${NAME}"
SIZE=147951465
SHA256=60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe
SHA1=465707469ff3a37a2b9b8d8f89f2f99de7299dac

usage() { echo "usage: $0 DIRECTORY [--from FILE]" >&2; exit 2; }
[ $# -ge 1 ] || usage
DEST=$1
shift
FROM=
if [ $# -gt 0 ]; then
    [ "$1" = "--from" ] && [ $# -eq 2 ] || usage
    FROM=$2
fi

mkdir -p "$DEST"
TARGET="$DEST/$NAME"
if [ -f "$TARGET" ] && [ "$(sha256sum "$TARGET" | cut -d' ' -f1)" = "$SHA256" ]; then
    echo "$TARGET is already provisioned and verified"
    exit 0
fi

TMP=$(mktemp "$DEST/.${NAME}.XXXXXX")
trap 'rm -f "$TMP"' EXIT INT TERM
if [ -n "$FROM" ]; then
    cp "$FROM" "$TMP"
else
    curl --fail --location --proto '=https' --tlsv1.2 --max-time 1800 --output "$TMP" "$URL"
fi

actual_size=$(wc -c < "$TMP" | tr -d ' ')
actual_sha256=$(sha256sum "$TMP" | cut -d' ' -f1)
actual_sha1=$(sha1sum "$TMP" | cut -d' ' -f1)
[ "$actual_size" = "$SIZE" ] || { echo "size mismatch: $actual_size (expected $SIZE)" >&2; exit 1; }
[ "$actual_sha256" = "$SHA256" ] || { echo "SHA-256 mismatch: $actual_sha256" >&2; exit 1; }
[ "$actual_sha1" = "$SHA1" ] || { echo "SHA-1 mismatch: $actual_sha1" >&2; exit 1; }

chmod 0444 "$TMP"
mv -f "$TMP" "$TARGET"
trap - EXIT INT TERM
echo "Provisioned $TARGET"
echo "  size    $SIZE bytes"
echo "  sha256  $SHA256"
echo "  sha1    $SHA1"
echo "  source  $URL"
