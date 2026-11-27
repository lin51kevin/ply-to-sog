#!/bin/sh
# Entry point that picks the SOG format per PLY by size: > 3 GiB -> lod (2 levels), otherwise streamed.
# Each PLY is converted, verified and then packed (<ply dir>/sog -> <ply name>.sog) on its own, so a failure
# or an interruption only affects the file in progress.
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

Output is always written beside each PLY (--beside). Files are processed one at a
time: after a PLY converts and verifies cleanly, <ply dir>/sog is packed into
<ply dir>/<ply name>.sog (an uncompressed ZIP) and the sog directory is removed.
A failure is recorded and the run continues with the next file; the exit code is
non-zero if any file failed. A PLY whose <ply name>.sog already exists is skipped
unless --overwrite is given, so an interrupted run can simply be started again.

  --no-pack   keep the sog directory instead of packing it

One combined report is written to <report> (default: <out>/report.json).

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

# Positional params are the user's ply-to-sog options; the file is appended after them.
convert_one() {
    file=$1 format=$2 report=$3
    shift 3
    set -- "$@" --beside --report "$report" --format "$format"
    if [ "$format" = lod ]; then
        set -- "$@" --lod-levels "$LOD_LEVELS"
    fi
    set -- "$@" "$file"

    if [ -x "$HERE/ply-to-sog" ]; then
        "$HERE/ply-to-sog" "$@"
    elif [ -f "$HERE/ply-to-sog.exe" ]; then
        "$HERE/ply-to-sog.exe" "$@"
    else
        "$NODE" "$HERE/ply-to-sog.mjs" "$@"
    fi
}

# Only called after a clean conversion: the sog directory is deleted once its archive is written.
pack_one() {
    sog_dir=$(dirname "$1")/sog
    if [ ! -d "$sog_dir" ]; then
        echo "   no $sog_dir to pack"
        return 0
    fi
    echo "   pack $sog_dir"
    if "$NODE" "$ZIP_DIR" "$sog_dir" "${1%.*}.sog" < /dev/null; then
        rm -rf "$sog_dir"
    else
        echo "auto-convert: packing failed, kept $sog_dir" >&2
        return 1
    fi
}

# $1 = file list, $2 = format; the remaining params are the user's ply-to-sog options.
process_list() {
    list=$1 format=$2
    shift 2
    while IFS= read -r f; do
        INDEX=$((INDEX + 1))
        echo "== [$INDEX/$TOTAL] $f (--format $format)"
        s=0
        # A sog directory left by an earlier run may be incomplete, and ply-to-sog treats an existing output as done.
        if [ "$PACK" = 1 ] && [ -d "$(dirname "$f")/sog" ]; then
            echo "   removing stale $(dirname "$f")/sog"
            rm -rf "$(dirname "$f")/sog"
        fi
        # stdin is redirected so the launcher cannot consume the list being read
        convert_one "$f" "$format" "$TMP/report-$(printf '%05d' "$INDEX").json" "$@" < /dev/null || s=$?
        if [ "$s" -eq 0 ] && [ "$PACK" = 1 ]; then
            pack_one "$f" || s=$?
        fi
        if [ "$s" -ne 0 ]; then
            echo "   FAILED (exit $s): $f" >&2
            printf '%s\n' "$f" >> "$TMP/failed"
            if [ "$s" -gt "$RC" ]; then
                RC=$s
            fi
        fi
    done < "$list"
}

# Merges the per-file reports; also runs on interruption so finished files stay in the report.
finish() {
    set +e
    if [ -n "$REPORT" ]; then
        set -- "$TMP"/report-*.json
        if [ -e "$1" ]; then
            "$NODE" -e "const fs=require('fs'),path=require('path');const [out,...files]=process.argv.slice(1);fs.mkdirSync(path.dirname(path.resolve(out)),{recursive:true});fs.writeFileSync(out,JSON.stringify(files.flatMap((f)=>JSON.parse(fs.readFileSync(f,'utf8'))),null,2));" "$REPORT" "$@" || echo "auto-convert: could not write report $REPORT" >&2
        fi
    fi
    rm -rf "$TMP"
}

REPORT=
TMP=$(mktemp -d)
trap finish EXIT
trap 'exit 130' INT TERM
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

TOTAL=$(cat "$TMP/lod" "$TMP/streamed" | wc -l | tr -d ' ')
INDEX=0
RC=0
: > "$TMP/failed"
process_list "$TMP/lod" lod "$@"
process_list "$TMP/streamed" streamed "$@"

FAILED=$(wc -l < "$TMP/failed" | tr -d ' ')
echo "== done: $((TOTAL - FAILED))/$TOTAL succeeded, report: $REPORT"
if [ "$FAILED" -gt 0 ]; then
    echo "failed files:" >&2
    sed 's/^/   /' "$TMP/failed" >&2
fi
exit "$RC"
