#!/usr/bin/env bash
set -euo pipefail

PROJECT=${PROJECT:-rustatian}
REGION=${REGION:-europe-west4}
RIG_NAME=${RIG_NAME:-rapira-bench}
LABEL_FILTER="labels.project=$RIG_NAME"

gcloudx() {
  command gcloud "--project=$PROJECT" "$@"
}

instances=$(gcloudx compute instances list --filter="$LABEL_FILTER" --format='value(name,zone.basename())')
firewalls=$(gcloudx compute firewall-rules list --filter="name=(${RIG_NAME}-ssh ${RIG_NAME}-internal ${RIG_NAME}-deny-ingress)" --format='value(name)')
policies=$(gcloudx compute resource-policies list --regions="$REGION" --filter="name=$RIG_NAME" --format='value(name)')

echo "nuke will delete (project=$PROJECT; instances by label project=$RIG_NAME; firewalls and placement policies by prefix $RIG_NAME):"
echo "  instances: ${instances:-none}"
echo "  firewalls: ${firewalls:-none}"
echo "  placement policies: ${policies:-none}"

err=$(mktemp)
trap 'rm -f "$err"' EXIT
rc=0
inst_rc=0

if [ -n "$instances" ]; then
  while IFS=$'\t' read -r name zone; do
    [ -n "$name" ] || continue
    if gcloudx compute instances delete "$name" --zone="$zone" --quiet 2>"$err"; then
      echo "deleted instance $name ($zone)"
    elif grep -qi 'not found' "$err"; then
      echo "instance $name ($zone) already deleted"
    else
      cat "$err" >&2
      echo "ERROR: could not delete instance $name ($zone); rerun make nuke" >&2
      rc=1
      inst_rc=1
    fi
  done <<<"$instances"
fi

if [ "$inst_rc" = 0 ]; then
  while IFS= read -r fw; do
    [ -n "$fw" ] || continue
    if gcloudx compute firewall-rules delete "$fw" --quiet 2>"$err"; then
      echo "deleted firewall rule $fw"
    elif grep -qi 'not found' "$err"; then
      echo "firewall rule $fw already deleted"
    else
      cat "$err" >&2
      echo "ERROR: could not delete firewall rule $fw; rerun make nuke" >&2
      rc=1
    fi
  done <<<"$firewalls"
else
  echo "skipping firewall deletion because an instance remains; rerun make nuke" >&2
fi

while IFS= read -r p; do
  [ -n "$p" ] || continue
  ok=0
  for _ in $(seq 1 6); do
    if gcloudx compute resource-policies delete "$p" --region="$REGION" --quiet 2>"$err"; then
      echo "deleted placement policy $p"
      ok=1
      break
    fi
    if grep -qi 'not found' "$err"; then
      ok=1
      break
    fi
    if ! grep -qiE 'in use|being used' "$err"; then
      break
    fi
    echo "  $p still in use; retrying in 10s"
    sleep 10
  done
  [ "$ok" = 1 ] || { cat "$err" >&2; echo "ERROR: could not delete placement policy $p; rerun make nuke" >&2; rc=1; }
done <<<"$policies"

echo "leftover sweep (reported, not deleted):"
disks=$(gcloudx compute disks list --filter="$LABEL_FILTER AND -users:*" --format='value(name,zone.basename())')
echo "  unattached disks: ${disks:-none}"
if [ "$rc" = 0 ]; then
  echo "nuke done; a later 'make up' recreates everything (run it after this, never before)"
else
  echo "nuke INCOMPLETE; see the errors above"
fi
exit "$rc"
