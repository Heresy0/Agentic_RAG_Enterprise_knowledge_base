#!/usr/bin/env bash
set +x
set -euo pipefail

readonly repository='ghcr.io/heresy0/enterprise-knowledge-tokyo'
readonly vector_repository='ghcr.io/heresy0/sopilot-vector-sync-worker'

if [[ ${GITHUB_REF:-} != refs/heads/release/tokyo ||
      ! ${GITHUB_SHA:-} =~ ^[a-f0-9]{40}$ ||
      ! ${IMAGE_DIGEST:-} =~ ^sha256:[a-f0-9]{64}$ ||
      ! ${VECTOR_IMAGE_DIGEST:-} =~ ^sha256:[a-f0-9]{64}$ ]]; then
  printf 'The approved release commit or image digest is invalid.\n' >&2
  exit 1
fi

if [[ ! ${TOKYO_DEPLOY_SSH_HOST:-} =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ||
      ! ${TOKYO_DEPLOY_SSH_USER:-} =~ ^[a-z_][a-z0-9_-]*$ ||
      ${TOKYO_DEPLOY_SSH_USER:-} == root ||
      -z ${TOKYO_DEPLOY_SSH_PRIVATE_KEY:-} ||
      -z ${TOKYO_DEPLOY_SSH_KNOWN_HOSTS:-} ]]; then
  printf 'The protected Tokyo deployment SSH configuration is incomplete or invalid.\n' >&2
  exit 1
fi

actor=${GITHUB_ACTOR:-}
declare +x registry_token="${GH_TOKEN:-}"
actor_pattern='^[A-Za-z0-9]([A-Za-z0-9-]{0,37}[A-Za-z0-9])?$'
bot_pattern='^[A-Za-z0-9]([A-Za-z0-9-]{0,63}[A-Za-z0-9])?\[bot\]$'
if [[ ! $actor =~ $actor_pattern && ! $actor =~ $bot_pattern ]] ||
   [[ ! $registry_token =~ ^[A-Za-z0-9_.-]+$ ]] ||
   (( ${#registry_token} < 20 || ${#registry_token} > 2048 )); then
  printf 'The read-only registry credentials are missing or invalid.\n' >&2
  exit 1
fi

umask 077
credentials=$(mktemp -d)
private_key="$credentials/id"
known_hosts="$credentials/known_hosts"
trap 'rm -f -- "$private_key" "$known_hosts"; rmdir -- "$credentials"' EXIT
printf '%s\n' "$TOKYO_DEPLOY_SSH_PRIVATE_KEY" > "$private_key"
printf '%s\n' "$TOKYO_DEPLOY_SSH_KNOWN_HOSTS" > "$known_hosts"
unset TOKYO_DEPLOY_SSH_PRIVATE_KEY TOKYO_DEPLOY_SSH_KNOWN_HOSTS

if ! ssh-keygen -F "$TOKYO_DEPLOY_SSH_HOST" -f "$known_hosts" >/dev/null; then
  printf 'No pinned SSH host key was configured for the Tokyo deployment host.\n' >&2
  exit 1
fi

current_commit=$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/release/tokyo" --jq '.object.sha')
if [[ "$current_commit" != "$GITHUB_SHA" ]]; then
  printf 'The release branch now points to %s. Review that candidate instead.\n' "$current_commit" >&2
  exit 1
fi
unset GH_TOKEN

builtin printf '{"api_image":"%s@%s","vector_image":"%s@%s","revision":"%s","registry_user":"%s","registry_token":"%s"}\n' \
  "$repository" "$IMAGE_DIGEST" "$vector_repository" "$VECTOR_IMAGE_DIGEST" "$GITHUB_SHA" "$actor" "$registry_token" |
  ssh -F /dev/null -T -i "$private_key" \
    -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
    -o UserKnownHostsFile="$known_hosts" -o GlobalKnownHostsFile=/dev/null \
    -o ClearAllForwardings=yes -o ConnectTimeout=10 \
    -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    -l "$TOKYO_DEPLOY_SSH_USER" -- "$TOKYO_DEPLOY_SSH_HOST" sopilot-tokyo-deploy
