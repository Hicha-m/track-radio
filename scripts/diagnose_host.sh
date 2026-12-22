#!/usr/bin/env bash
# Read-only, aggregates only: where the server's time goes (run on the VPS, on stdin).
set -u
echo "== host"
nproc; free -m | sed -n 2,3p; df -h / | tail -1
read -r _ u n s i w q sq st _ < /proc/stat
echo "since boot: user=$u nice=$n system=$s idle=$i iowait=$w steal=$st"
sleep 20
read -r _ u2 n2 s2 i2 w2 q2 sq2 st2 _ < /proc/stat
total=$((u2+n2+s2+i2+w2+q2+sq2+st2-u-n-s-i-w-q-sq-st))
echo "last 20 s (%): user=$((100*(u2+n2-u-n)/total)) system=$((100*(s2-s)/total)) idle=$((100*(i2-i)/total)) iowait=$((100*(w2-w)/total)) steal=$((100*(st2-st)/total))"
echo "== disk: backups, volume, images"
# Sizes from file metadata only: nothing is read.
ls -l "$HOME/track-radio/backups" 2>/dev/null | tail -n +2 | awk '{print $NF}' | while read -r d; do
  echo "$d $(stat -c %s "$HOME/track-radio/backups/$d/database.sqlite" 2>/dev/null | awk '{printf "%d MiB", $1/1048576}')"
done
timeout 20 docker exec track-radio-api-1 sh -c 'ls -l /app/data' | awk '{print int($5/1048576) " MiB", $NF}'
timeout 40 docker images --format '{{.Repository}} {{.Tag}} {{.Size}}' | sort | uniq -c | sort -rn | head -40
echo "== pressure (share of time something waits)"
for r in cpu memory io; do echo "$r: $(head -1 /proc/pressure/$r 2>/dev/null)"; done
echo "== swap traffic (pages since boot)"; grep -E '^pswp(in|out) |^pgmajfault ' /proc/vmstat
echo "== containers, average since their start"
docker ps --format '{{.ID}} {{.Names}}' | while read -r id name; do
  full=$(docker inspect -f '{{.Id}}' "$id"); started=$(date -d "$(docker inspect -f '{{.State.StartedAt}}' "$id")" +%s)
  group=$(find /sys/fs/cgroup -maxdepth 4 -type d -name "*$full*" 2>/dev/null | head -1)
  [ -n "$group" ] || { echo "$name: cgroup not found"; continue; }
  age=$(( $(date +%s) - started ))
  usage=$(awk '/^usage_usec/{print $2}' "$group/cpu.stat"); throttled=$(awk '/^throttled_usec/{print $2}' "$group/cpu.stat")
  echo "$name: age=${age}s cpu=$((usage/10000/age))% throttled=$((${throttled:-0}/10000/age))% mem=$(($(cat "$group/memory.current")/1048576))MiB swap=$(($(cat "$group/memory.swap.current")/1048576))MiB majfault=$(awk '/^pgmajfault/{print $2}' "$group/memory.stat") io=$(awk '{for(k=2;k<=NF;k++){split($k,a,"=");t[a[1]]+=a[2]}} END{printf "read=%dMiB write=%dMiB rios=%d wios=%d",t["rbytes"]/1048576,t["wbytes"]/1048576,t["rios"],t["wios"]}' "$group/io.stat")"
done
echo "== other processes, CPU time"; ps -eo comm,time,rss --sort=-time | head -12
