#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
dest=${YADA_PLUGINS_DIR:-"$root/plugins"}
manifest="$root/plugins.txt"
requested_tag=${YADA_PLUGIN_TAG:-}
mkdir -p "$dest"

checkout_tag() {
  repo=$1
  if [ -n "$requested_tag" ] && git -C "$repo" show-ref --verify --quiet "refs/tags/$requested_tag"; then
    git -C "$repo" checkout --detach "$requested_tag"
    return
  fi
  latest_tag=$(git -C "$repo" tag --sort=-version:refname | head -n 1 || true)
  if [ -n "$latest_tag" ]; then
    git -C "$repo" checkout --detach "$latest_tag"
    return
  fi
  echo "warning: $(basename "$repo") has no tags; using default branch" >&2
}

while IFS="$(printf '\t')" read -r name url; do
  name=$(printf '%s' "$name" | tr -d '\r')
  url=$(printf '%s' "$url" | tr -d '\r')
  [ -n "${name:-}" ] || continue
  case "$name" in \#*) continue ;; esac
  if [ -d "$dest/$name/.git" ] || [ -f "$dest/$name/.git" ]; then
    git -C "$dest/$name" fetch --tags --force --prune --prune-tags --quiet || true
    checkout_tag "$dest/$name"
    continue
  fi
  case "$url" in
    git@github.com:*) url="https://github.com/${url#git@github.com:}" ;;
  esac
  tmp=$(mktemp -d)
  if git clone --depth 1 "$url" "$tmp/$name" && [ -f "$tmp/$name/handlers.py" ]; then
    git -C "$tmp/$name" fetch --tags --force --prune --prune-tags --quiet || true
    checkout_tag "$tmp/$name"
    rm -rf "$dest/$name"
    mv "$tmp/$name" "$dest/$name"
  else
    echo "skip $name (clone failed)"
  fi
  rm -rf "$tmp"
done < "$manifest"
