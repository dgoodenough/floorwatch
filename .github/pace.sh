#!/usr/bin/env bash
# How hard update-feed.yml should work right now. Prints two words:
#   session 0    weekdays 8am-midnight Eastern: refresh every minute, start the next run at once
#   quiet 720    nights and weekends: refresh once, wait this many seconds, then start the next run
# The quiet wait is cut short so that a weekday's first full-speed run starts at 8am. Keep it well
# under the 20 minutes after which the page calls the feed stale (renderStatus in docs/index.html).
# Optional argument: a Unix time to use instead of now (for tests).
set -euo pipefail
export TZ=America/New_York
now=${1:-$(date +%s)}
read -r dow hour min sec < <(date -d "@$now" "+%u %-H %-M %-S")

if [ "$dow" -le 5 ] && [ "$hour" -ge 8 ]; then
  echo "session 0"
  exit
fi
wait=720
if [ "$dow" -le 5 ]; then
  until8=$(( 8 * 3600 - hour * 3600 - min * 60 - sec ))
  if [ "$until8" -lt "$wait" ]; then wait=$until8; fi
fi
echo "quiet $wait"
