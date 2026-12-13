#!/bin/bash
# Downloads every model listed in the selected MODEL_PROFILES manifests onto the network volume.
# Idempotent (skips existing files) and serialized with flock on $VOL_ROOT/.populate.lock.
#
# Env:
#   VOL_ROOT        mount point of the network volume   (default /runpod-volume)
#   MODEL_PROFILES  comma-separated profile names       (default core,mmh3)
#   MANIFESTS_DIR   directory with <profile>.txt files  (default: ./manifests)
#   MANIFEST        optional single manifest file override
#   HF_TOKEN        optional Hugging Face token for gated repos
set -uo pipefail

VOL_ROOT="${VOL_ROOT:-/runpod-volume}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFESTS_DIR="${MANIFESTS_DIR:-$SCRIPT_DIR/manifests}"
MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"
MANIFEST="${MANIFEST:-}"
M="$VOL_ROOT/models"

if [ ! -d "$VOL_ROOT" ]; then
    echo "populate: $VOL_ROOT not mounted — nothing to do"
    exit 0
fi

MERGED_MANIFEST=""
cleanup_tmp() {
    [ -n "$MERGED_MANIFEST" ] && rm -f "$MERGED_MANIFEST"
}
trap cleanup_tmp EXIT

if [ -n "$MANIFEST" ]; then
    if [ ! -f "$MANIFEST" ]; then
        echo "populate: manifest not found at $MANIFEST" >&2
        exit 1
    fi
    ACTIVE_MANIFEST="$MANIFEST"
else
    MERGED_MANIFEST="/tmp/merged-manifest.$$.txt"
    : > "$MERGED_MANIFEST"
    IFS=',' read -ra PROFILES <<< "$MODEL_PROFILES"
    for raw_p in "${PROFILES[@]}"; do
        p="$(echo "$raw_p" | xargs)"
        [ -z "$p" ] && continue
        pfile="$MANIFESTS_DIR/${p}.txt"
        if [ -f "$pfile" ]; then
            cat "$pfile" >> "$MERGED_MANIFEST"
            printf '\n' >> "$MERGED_MANIFEST"
        else
            echo "populate: warning — profile manifest not found: $pfile" >&2
        fi
    done
    ACTIVE_MANIFEST="$MERGED_MANIFEST"
fi

exec 9>"$VOL_ROOT/.populate.lock"
flock 9

DEPRECATED="${DEPRECATED:-$SCRIPT_DIR/models-deprecated.txt}"
if [ -f "$DEPRECATED" ]; then
    while IFS=$'\t' read -r sub name; do
        case "$sub" in ''|\#*) continue;; esac
        dest="$M/$sub/$name"
        if [ -f "$dest" ]; then
            sz=$(du -h "$dest" | awk '{print $1}')
            rm -f "$dest"
            echo "populate: gc removed deprecated $sub/$name (freed $sz)"
        fi
    done < "$DEPRECATED"
fi

echo "populate: profiles=${MODEL_PROFILES} free space on $VOL_ROOT: $(df -h "$VOL_ROOT" | awk 'NR==2{print $4" of "$2}')"
total=$(grep -vc '^\s*\(#\|$\)' "$ACTIVE_MANIFEST" || true)
done_n=0
mkdir -p "$M"

while IFS=$'\t' read -r sub name url; do
    case "$sub" in ''|\#*) continue;; esac
    done_n=$((done_n + 1))
    dest="$M/$sub/$name"
    if [ -f "$dest" ]; then
        echo "populate: [$done_n/$total] skip $name (present)"
        continue
    fi
    echo "populate: [$done_n/$total] downloading $name -> models/$sub/"
    mkdir -p "$M/$sub"
    ok=0
    if command -v aria2c >/dev/null 2>&1; then
        aria_hdr=()
        [ -n "${HF_TOKEN:-}" ] && aria_hdr=(--header="Authorization: Bearer $HF_TOKEN")
        if aria2c -q -x 16 -s 16 -k 1M --continue=true --file-allocation=none \
            --allow-overwrite=true --auto-file-renaming=false --max-tries=5 --retry-wait=3 --timeout=60 \
            "${aria_hdr[@]}" -d "$M/$sub" -o "$name.tmp" "$url" && [ -f "$dest.tmp" ]; then
            mv -f "$dest.tmp" "$dest"; ok=1
        fi
    fi
    if [ "$ok" = 0 ] && command -v hf >/dev/null 2>&1 && [[ "$url" =~ ^https://huggingface\.co/ ]]; then
        repo_id=$(echo "$url" | awk -F/ '{print $4"/"$5}')
        repo_path=$(echo "$url" | sed -E 's#https?://[^/]+/[^/]+/[^/]+/resolve/[^/]+/(.+)#\1#')
        tmp_dir="$M/$sub/.tmp_hf_$name"
        mkdir -p "$tmp_dir"
        export HF_XET_HIGH_PERFORMANCE=1 HF_XET_CACHE="$VOL_ROOT/.xet_cache"
        if hf download "$repo_id" "$repo_path" --local-dir "$tmp_dir" && [ -f "$tmp_dir/$repo_path" ]; then
            mv -f "$tmp_dir/$repo_path" "$dest"; ok=1
        fi
        [ "$ok" = 1 ] && rm -rf "$tmp_dir"
    fi
    if [ "$ok" = 0 ]; then
        hdr=()
        [ -n "${HF_TOKEN:-}" ] && hdr=(--header="Authorization: Bearer $HF_TOKEN")
        if wget -q --continue --tries=5 --timeout=60 "${hdr[@]}" -O "$dest.tmp" "$url"; then
            mv "$dest.tmp" "$dest"; ok=1
        else
            echo "populate: FAILED $name (kept .tmp for resume) — free space: $(df -h "$M" | awk 'NR==2{print $4}')" >&2
        fi
    fi
done < "$ACTIVE_MANIFEST"

echo "populate: done — $M"
