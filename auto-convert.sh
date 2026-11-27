#!/bin/sh
# Entry point that picks the SOG format per PLY by size: > 3 GiB -> lod (2 levels), otherwise streamed,
# then packs each <ply dir>/sog into <ply name>.sog next to the PLY and removes the sog directory.
set -eu

THRESHOLD=3221225472
LOD_LEVELS=2

HERE=$(cd "$(dirname "$0")" && pwd)

usage() {
    cat <<'EOF'
Usage: auto-convert.sh [--no-pack] <input.ply|dir>... [-- <ply-to-sog options>]

Each PLY larger than 3 GiB is converted with --format lod --lod-levels 2,
every other PLY with --format streamed. Directories are scanned recursively
(road_mesh*.ply and files under --min-mb, default 100, are skipped).
Options after "--" are passed to ply-to-sog as is, except --format and --lod-levels.

Output is always written beside each PLY (--beside). After a batch converts and
verifies cleanly, <ply dir>/sog is packed into <ply dir>/<ply name>.sog (an
uncompressed ZIP) and the sog directory is removed. A PLY whose <ply name>.sog
already exists is skipped unless --overwrite is given.

  --no-pack   keep the sog directory instead of packing it

Reports are written per format: <report>-lod.json and <report>-streamed.json
(default report: <out>/report.json).

Environment: PLY_TO_SOG_NODE overrides the node executable.
EOF
}

die() {
    echo "auto-convert: $*" >&2
    exit 2
}

if [ -x "$HERE/runtime/node" ]; then
    NODE=$HERE/runtime/node
elif [ -f "$HERE/runtime/node.exe" ]; then
    NODE=$HERE/runtime/node.exe
else
    NODE=${PLY_TO_SOG_NODE:-node}
fi

if [ -f "$HERE/app/zip-dir.mjs" ]; then
    ZIP_DIR=$HERE/app/zip-dir.mjs
else
    ZIP_DIR=$HERE/zip-dir.mjs
fi

# Positional params are the user's ply-to-sog options; files are appended after them.
run_batch() {
    list=$1 format=$2 report=$3
    shift 3
    count=$(wc -l < "$list" | tr -d ' ')
    [ "$count" -gt 0 ] || return 0

    echo "== $count file(s) -> --format $format"
    set -- "$@" --beside --report "$report" --format "$format"
    if [ "$format" = lod ]; then
        set -- "$@" --lod-levels "$LOD_LEVELS"
    fi
    while IFS= read -r f; do
        set -- "$@" "$f"
    done < "$list"

    if [ -x "$HERE/ply-to-sog" ]; then
        "$HERE/ply-to-sog" "$@"
    elif [ -f "$HERE/ply-to-sog.exe" ]; then
        "$HERE/ply-to-sog.exe" "$@"
    else
        "$NODE" "$HERE/ply-to-sog.mjs" "$@"
    fi
}

# Only called after a clean batch: the sog directory is deleted once its archive is written.
pack_batch() {
    while IFS= read -r f; do
        sog_dir=$(dirname "$f")/sog
        dest=${f%.*}.sog
        if [ ! -d "$sog_dir" ]; then
            echo "   no $sog_dir to pack"
            continue
        fi
        echo "== pack $sog_dir"
        if "$NODE" "$ZIP_DIR" "$sog_dir" "$dest" < /dev/null; then
            rm -rf "$sog_dir"
        else
            echo "auto-convert: packing failed, kept $sog_dir" >&2
            return 1
        fi
    done < "$1"
}

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
: > "$TMP/inputs"
PACK=1

while [ $# -gt 0 ]; do
    case $1 in
        -h|--help) usage; exit 0 ;;
        --no-pack) PACK=0; shift ;;
        --) shift; break ;;
        *) printf '%s\n' "$1" >> "$TMP/inputs"; shift ;;
    esac
done

[ -s "$TMP/inputs" ] || { usage >&2; exit 2; }

MIN_MB=100
OUT=out
REPORT=
OVERWRITE=0
prev=
for a in "$@"; do
    case $prev in
        --min-mb) MIN_MB=$a ;;
        --out) OUT=$a ;;
        --report) REPORT=$a ;;
    esac
    case $a in
        --format|--lod-levels) die "$a is chosen automatically, remove it" ;;
        --beside) ;;
        --overwrite) OVERWRITE=1 ;;
        --verify-only) PACK=0 ;;
    esac
    prev=$a
done
case $MIN_MB in
    ''|*[!0-9]*) die "--min-mb must be a non-negative integer" ;;
esac
MIN_BYTES=$((MIN_MB * 1048576))
[ -n "$REPORT" ] || REPORT=$OUT/report.json
REPORT_BASE=${REPORT%.json}

: > "$TMP/lod"
: > "$TMP/streamed"
SKIPPED=0

file_size() {
    wc -c < "$1" | tr -d ' '
}

classify() {
    if [ "$OVERWRITE" = 0 ] && [ "$PACK" = 1 ] && [ -f "${1%.*}.sog" ]; then
        echo "skip (already packed): ${1%.*}.sog"
        SKIPPED=$((SKIPPED + 1))
        return 0
    fi
    if [ "$(file_size "$1")" -gt "$THRESHOLD" ]; then
        printf '%s\n' "$1" >> "$TMP/lod"
    else
        printf '%s\n' "$1" >> "$TMP/streamed"
    fi
}

while IFS= read -r input; do
    if [ -f "$input" ]; then
        classify "$input"
    elif [ -d "$input" ]; then
        find "$input" -type f -iname '*.ply' ! -iname 'road_mesh*' > "$TMP/found"
        while IFS= read -r f; do
            if [ "$(file_size "$f")" -ge "$MIN_BYTES" ]; then
                classify "$f"
            fi
        done < "$TMP/found"
    else
        die "no such file or directory: $input"
    fi
done < "$TMP/inputs"

[ -s "$TMP/lod" ] || [ -s "$TMP/streamed" ] || {
    [ "$SKIPPED" -gt 0 ] && exit 0
    die "No PLY files found"
}

rc=0
for format in lod streamed; do
    s=0
    run_batch "$TMP/$format" "$format" "$REPORT_BASE-$format.json" "$@" || s=$?
    if [ "$s" -eq 0 ] && [ "$PACK" = 1 ]; then
        pack_batch "$TMP/$format" || s=$?
    fi
    if [ "$s" -gt "$rc" ]; then
        rc=$s
    fi
done
exit "$rc"
