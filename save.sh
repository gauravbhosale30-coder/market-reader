#!/bin/bash
# Commits what a run wrote to the private store and brings in what others saved meanwhile. Prints one word.
# Needs STORE, DATA and TOKEN. Usage: save.sh <mode>
cd "$STORE" || { echo "not saved"; exit 1; }
git config user.name reader; git config user.email reader@localhost
remote() { git -c http.extraheader="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$TOKEN" | base64 -w0)" "$@"; }
[ -z "$TOKEN" ] && remote() { git "$@"; }
branch=$(git rev-parse --abbrev-ref HEAD)
{
  git add -A "${DATA:-data}"
  git diff --cached --quiet || git commit -qm "$1 $(date -u +%F_%H%M)"
  for i in 1 2 3 4 5; do  # another job may save at the same moment: take its work in and try again
    remote pull -q --rebase origin "$branch" && remote push -q origin "HEAD:$branch" && ok=1 && break
    git rebase --abort
    sleep $((i * ${WAIT:-10}))
  done
} > /dev/null 2>&1
[ -n "$ok" ] && echo saved || { echo "not saved"; exit 1; }
