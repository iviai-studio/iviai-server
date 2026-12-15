#!/bin/bash
# Downloads every model listed in the selected MODEL_PROFILES manifests onto the network volume.
# Idempotent (skips existing files) and serialized with flock on $VOL_ROOT/.populate.lock.
#
# Env:
#   VOL_ROOT        mount point of the network volume   (default /runpod-volume)
#   MODEL_PROFILES  comma-separated profile names       (default core,mmh3)
#   MANIFESTS_DIR   directory with <profile>.txt files  (default: ./manifests)
#   MANIFEST        optional single manifest file override
#   PREP_STATUS     JSON status file path               (default /tmp/comfy-prep.status.json)
#   HF_TOKEN        optional Hugging Face token for gated repos
set -uo pipefail

VOL_ROOT="${VOL_ROOT:-/runpod-volume}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFESTS_DIR="${MANIFESTS_DIR:-$SCRIPT_DIR/manifests}"
MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"
MANIFEST="${MANIFEST:-}"
PREP_STATUS="${PREP_STATUS:-/tmp/comfy-prep.status.json}"
M="$VOL_ROOT/models"

expand_profiles() {
    local raw_csv="$1"
    local out=()
    local seen=" "
    local raw_p p sub
    IFS=',' read -ra _parts <<< "$raw_csv"
    for raw_p in "${_parts[@]}"; do
        p="$(echo "$raw_p" | xargs)"
        [ -z "$p" ] && continue
        case "$p" in
            qwen-all) _expanded=("qwen21" "krea2" "pimpmypony") ;;
            *)        _expanded=("$p") ;;
        esac
        for sub in "${_expanded[@]}"; do
            if [[ "$seen" != *" $sub "* ]]; then
                seen="${seen}${sub} "
                out+=("$sub")
            fi
        done
    done
    local IFS=','
    echo "${out[*]}"
}

EXPANDED_PROFILES="$(expand_profiles "$MODEL_PROFILES")"
[ -n "$EXPANDED_PROFILES" ] || EXPANDED_PROFILES="$MODEL_PROFILES"

write_prep_status() {
    local status="$1"
    local err_msg="${2:-}"
    local total_n="${3:-0}"
    local ok_n="${4:-0}"
    local skip_n="${5:-0}"
    local fail_n="${6:-0}"
    local failed_list="${7:-}"
    if command -v python3 >/dev/null 2>&1; then
        python3 - "$PREP_STATUS" "$status" "$VOL_ROOT" "$EXPANDED_PROFILES" "$total_n" "$ok_n" "$skip_n" "$fail_n" "$err_msg" "$failed_list" << 'PY' || true
import json, sys, time
path, status, vol_root, profiles, total_n, ok_n, skip_n, fail_n, err_msg, failed_raw = sys.argv[1:11]
failed_models = [x for x in failed_raw.split("\n") if x.strip()]
payload = {
    "status": status,
    "vol_root": vol_root,
    "profiles": [p.strip() for p in profiles.split(",") if p.strip()],
    "total": int(total_n),
    "downloaded": int(ok_n),
    "skipped": int(skip_n),
    "failed": int(fail_n),
    "failed_models": failed_models,
    "error": err_msg or None,
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f)
import os
os.replace(tmp, path)
PY
    fi
}

if [ ! -d "$VOL_ROOT" ]; then
    echo "populate: $VOL_ROOT not mounted — nothing to do"
    write_prep_status "skipped" "$VOL_ROOT not mounted"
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
        write_prep_status "error" "manifest not found at $MANIFEST"
        exit 1
    fi
    ACTIVE_MANIFEST="$MANIFEST"
else
    RAW_MANIFEST="/tmp/merged-manifest-raw.$$.txt"
    MERGED_MANIFEST="/tmp/merged-manifest.$$.txt"
    : > "$RAW_MANIFEST"
    IFS=',' read -ra PROFILES <<< "$EXPANDED_PROFILES"
    for p in "${PROFILES[@]}"; do
        [ -z "$p" ] && continue
        pfile="$MANIFESTS_DIR/${p}.txt"
        if [ -f "$pfile" ]; then
            cat "$pfile" >> "$RAW_MANIFEST"
            printf '\n' >> "$RAW_MANIFEST"
        else
            echo "populate: warning — profile manifest not found: $pfile" >&2
        fi
    done
    awk -F'\t' '!/^[[:space:]]*(#|$)/ && !seen[$1 "\t" $2]++' "$RAW_MANIFEST" > "$MERGED_MANIFEST"
    rm -f "$RAW_MANIFEST"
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

while IFS= read -r -d '' tmp; do
    base="$(basename "$tmp")"
    case "$base" in
        .tmp_hf_*) target="${base#.tmp_hf_}";;
        *.tmp)     target="${base%.tmp}";;
        *)         continue;;
    esac
    if ! grep -qF "$target" "$ACTIVE_MANIFEST"; then
        sz=$(du -sh "$tmp" 2>/dev/null | awk '{print $1}')
        rm -rf "$tmp"
        echo "populate: gc removed orphan partial $base (freed $sz)"
    fi
done < <(find "$M" -mindepth 2 \( -name '*.tmp' -o -name '.tmp_hf_*' \) -print0 2>/dev/null)

echo "populate: profiles=${EXPANDED_PROFILES} free space on $VOL_ROOT: $(df -h "$VOL_ROOT" | awk 'NR==2{print $4" of "$2}')"
total=$(grep -vc '^\s*\(#\|$\)' "$ACTIVE_MANIFEST" || true)
done_n=0
ok_n=0
skip_n=0
fail_n=0
failed_list=""
mkdir -p "$M"

while IFS=$'\t' read -r sub name url; do
    case "$sub" in ''|\#*) continue;; esac
    done_n=$((done_n + 1))
    dest="$M/$sub/$name"
    if [ -f "$dest" ]; then
        echo "populate: [$done_n/$total] skip $name (present)"
        skip_n=$((skip_n + 1))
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
        rm -rf "$tmp_dir"
        mkdir -p "$tmp_dir"
        export HF_HUB_ENABLE_HF_TRANSFER=1 HF_HUB_DISABLE_XET=1
        if hf download "$repo_id" "$repo_path" --local-dir "$tmp_dir" && [ -f "$tmp_dir/$repo_path" ]; then
            mv -f "$tmp_dir/$repo_path" "$dest"; ok=1
        fi
        rm -rf "$tmp_dir"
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
    if [ "$ok" = 1 ]; then
        ok_n=$((ok_n + 1))
    else
        fail_n=$((fail_n + 1))
        failed_list="${failed_list}${sub}/${name}"$'\n'
    fi
done < "$ACTIVE_MANIFEST"

if [ "$fail_n" -gt 0 ]; then
    err_msg="Failed to download ${fail_n} model(s) onto ${VOL_ROOT}"
    write_prep_status "partial" "$err_msg" "$total" "$ok_n" "$skip_n" "$fail_n" "$failed_list"
    echo "populate: completed with $fail_n failure(s) — $M" >&2
    exit 1
fi

write_prep_status "ok" "" "$total" "$ok_n" "$skip_n" "0" ""
echo "populate: done — $M"
