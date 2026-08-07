#!/bin/sh
# Apply the committed `main`-branch GitHub ruleset (D-06...D-10).
#
# This is a ONE-TIME OPERATOR ACTION, run with the developer's own `gh`
# credentials -- deliberately NOT a CI workflow step. Wiring this into CI
# would need a repository secret carrying ruleset-write scope, permanently
# widening the CI attack surface for what this repo only ever needs to do
# once (or rarely, on correction). `.github/workflows/ci.yml`'s own header
# already states it requests no repository secrets; this script keeps that
# true.
#
# D-07: the ruleset's `bypass_actors` grants the built-in Repository admin
# ROLE an always-bypass. Every commit in this repository's history has
# arrived by direct push (no PR-based merge has ever landed on `main`), and
# GitHub's required-status-checks rule gates direct pushes, not merely PR
# merges -- so without the bypass, this ruleset would reject the very push
# that applies it, and every subsequent GSD-executor push after that. The
# bypass is scoped to the ROLE, not to a named user or team, so it is
# revoked automatically by GitHub's own role model if the owner's role ever
# changes, rather than silently persisting under a name (T-13-32).
#
# D-09: idempotent by construction. `POST /repos/{o}/{r}/rulesets` always
# mints a NEW ruleset -- it is not idempotent on its own. Re-running a bare
# POST would leave two same-named rulesets both enforcing on the branch
# (T-13-35). This script resolves any existing ruleset of the same name
# first (step 2) and PUTs an update to it rather than POSTing a duplicate.
#
# Safe to re-run at any time.
#
# Usage:
#   tools/apply_main_ruleset.sh
#
# Requires: `gh` CLI, authenticated, with `repo` scope (verified present in
# this environment: `gh auth status`).

set -eu

RULESET_FILE="$(dirname "$0")/../.github/rulesets/main.json"
RULESET_NAME="main-branch-protection"

if [ ! -f "$RULESET_FILE" ]; then
  echo "FATAL: $RULESET_FILE not found -- run this script from a checkout that has committed it." >&2
  exit 1
fi

# --- Step 1: resolve owner/repo from the git remote, not hardcoded ---------
# Half of D-09's reproducibility point: this script must work unmodified on
# a fork, whose remote points at a different owner/repo.
REMOTE_URL="$(git config --get remote.origin.url)"
# Strips both the https:// and git@ remote URL forms down to "owner/repo",
# tolerating an optional trailing ".git".
OWNER_REPO="$(echo "$REMOTE_URL" \
  | sed -E 's#^git@github\.com:##; s#^https://github\.com/##; s#\.git$##')"

if [ -z "$OWNER_REPO" ]; then
  echo "FATAL: could not resolve owner/repo from remote.origin.url ($REMOTE_URL)" >&2
  exit 1
fi

echo "Target repository: $OWNER_REPO"
echo "Ruleset name:       $RULESET_NAME"
echo

# --- Step 2: look up any existing ruleset with this name --------------------
# WR-03 (13-REVIEW.md): don't blanket-swallow the exit code with `|| true` --
# that would convert a transient network failure, an expired/insufficiently
# -scoped token, or GitHub API rate limiting into the same empty-EXISTING_ID
# outcome as "no ruleset with this name exists yet", defeating this script's
# own idempotency guarantee (D-09) by falling through to a duplicate POST.
echo "Resolving any existing ruleset named '$RULESET_NAME'..."
if ! EXISTING_ID="$(gh api "repos/${OWNER_REPO}/rulesets" \
  --jq ".[] | select(.name==\"${RULESET_NAME}\") | .id")"; then
  echo "FATAL: could not list existing rulesets for ${OWNER_REPO} -- aborting rather than risking a duplicate create." >&2
  exit 1
fi

# Guard against more than one existing ruleset of the same name (e.g. from a
# prior run of the exact `|| true` bug this fixes): a multi-line EXISTING_ID
# would otherwise build a malformed `rulesets/<id1>\n<id2>` PUT URL below.
if [ "$(printf '%s\n' "$EXISTING_ID" | grep -c '^[0-9]\+$' || true)" -gt 1 ]; then
  echo "FATAL: found more than one existing ruleset named '$RULESET_NAME' -- resolve the duplicate by hand before re-running." >&2
  echo "$EXISTING_ID" >&2
  exit 1
fi

# --- Step 3: create (POST) if none exists, update (PUT) if one does --------
# `--method` is stated explicitly on both calls: sending a request body from
# a file via `--input` does not, by itself, imply which HTTP method is used.
if [ -z "$EXISTING_ID" ]; then
  echo "No existing ruleset found -- creating."
  gh api --method POST "repos/${OWNER_REPO}/rulesets" \
    -H "Accept: application/vnd.github+json" \
    --input "$RULESET_FILE"
  RULESET_ID="$(gh api "repos/${OWNER_REPO}/rulesets" \
    --jq ".[] | select(.name==\"${RULESET_NAME}\") | .id")"
else
  echo "Existing ruleset found (id=${EXISTING_ID}) -- updating."
  gh api --method PUT "repos/${OWNER_REPO}/rulesets/${EXISTING_ID}" \
    -H "Accept: application/vnd.github+json" \
    --input "$RULESET_FILE"
  RULESET_ID="$EXISTING_ID"
fi

echo
echo "Ruleset id: ${RULESET_ID}"

# --- Step 4: read the ruleset back and print what GitHub actually stored ---
# D-07/A1's verification path: an invalid actor_id/actor_type pair for
# bypass_actors would 422 on create; a clean read-back proves GitHub
# accepted the values as sent, not merely that the request didn't error.
echo
echo "Reading back the applied ruleset (what GitHub actually stored):"
gh api "repos/${OWNER_REPO}/rulesets/${RULESET_ID}"

# --- Step 5: print (never execute) the rollback command --------------------
# RESEARCH.md Pitfall 1's escape hatch: if the bypass_actors id turns out
# wrong (community-empirical, not in GitHub's official reference -- see
# RESEARCH.md Assumption A1) and the next direct push is rejected, delete
# the ruleset to restore the unprotected state, fix the JSON, and re-run
# this script. GitHub's web UI (Settings > Rules > Rulesets) is a second
# escape hatch -- repository administration through the UI is not itself
# gated by the ruleset it configures, so it works even if the API-driven
# push path is blocked.
echo
echo "Rollback command (NOT executed -- run by hand only if this ruleset needs to be removed):"
echo "  gh api --method DELETE repos/${OWNER_REPO}/rulesets/${RULESET_ID}"
