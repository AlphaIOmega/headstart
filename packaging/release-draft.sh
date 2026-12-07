#!/bin/bash
# Adds one platform's files to the DRAFT GitHub release for a tag, creating the draft if it is not there yet.
# Run by the release jobs of .github/workflows/windows.yml and macos.yml. Both jobs share one concurrency
# group ("release-<tag>"), so they run one after the other and never edit the draft at the same time.
#
#   packaging/release-draft.sh <tag> <notes-file> <sums-file> <file>...
#
# Environment: GH_TOKEN (contents: write) and REPO (owner/name).
#
# - Never publishes: it creates drafts only, and refuses to change a release that is already published.
#   A person reviews the draft and presses Publish.
# - <sums-file> lines ("<sha256>  <name>") are merged into the release's single SHA256SUMS.txt, replacing
#   lines for the same file names, so friends check every download against one list.
# - <notes-file> must start with a "## " heading. It is appended to the draft's notes unless a section with
#   that heading is already there (a re-run does not repeat it).
set -euo pipefail

[[ $# -ge 4 ]] || { echo "usage: $0 <tag> <notes-file> <sums-file> <file>..." >&2; exit 2; }
TAG="$1"; NOTES="$2"; SUMS="$3"; shift 3
: "${REPO:?REPO (owner/name) is required}"
[[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "tag $TAG is not vMAJOR.MINOR.PATCH" >&2; exit 1; }
HEADING="$(head -1 "$NOTES")"
[[ "$HEADING" == "## "* ]] || { echo "$NOTES must start with a '## ' heading" >&2; exit 1; }
for f in "$@"; do
  [[ -f "$f" ]] || { echo "missing $f" >&2; exit 1; }
  grep -q "  $(basename "$f")\$" "$SUMS" || { echo "$SUMS has no line for $(basename "$f")" >&2; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# One checksum list: the draft's lines (if any) first, ours replacing any for the same file name.
merge_sums() {
  tr -d '\r' < "$1" | cat - "$SUMS" | awk 'NF == 2 {
      name = $2; sub(/^\*/, "", name)
      if (!(name in line)) order[++n] = name
      line[name] = tolower($1) "  " name
    } END { for (i = 1; i <= n; i++) print line[order[i]] }' > "$WORK/SHA256SUMS.txt"
}

if ! IS_DRAFT="$(gh release view "$TAG" --repo "$REPO" --json isDraft --jq .isDraft 2>/dev/null)"; then
  merge_sums /dev/null
  gh release create "$TAG" --repo "$REPO" --draft --verify-tag --title "Headstart ${TAG#v}" \
    --notes-file "$NOTES" "$@" "$WORK/SHA256SUMS.txt"
  echo "Created draft release $TAG"
  exit 0
fi
[[ "$IS_DRAFT" == "true" ]] || { echo "release $TAG is already published; not changing it" >&2; exit 1; }

mkdir -p "$WORK/old"
gh release download "$TAG" --repo "$REPO" --pattern SHA256SUMS.txt --dir "$WORK/old" 2>/dev/null || true
touch "$WORK/old/SHA256SUMS.txt"
merge_sums "$WORK/old/SHA256SUMS.txt"

gh release upload "$TAG" --repo "$REPO" --clobber "$@" "$WORK/SHA256SUMS.txt"

gh release view "$TAG" --repo "$REPO" --json body --jq .body > "$WORK/body.md"
if ! grep -qxF "$HEADING" "$WORK/body.md"; then
  { cat "$WORK/body.md"; printf '\n\n'; cat "$NOTES"; } > "$WORK/new-body.md"
  gh release edit "$TAG" --repo "$REPO" --notes-file "$WORK/new-body.md"
fi
echo "Added $(printf '%s ' "$@")to draft release $TAG"
