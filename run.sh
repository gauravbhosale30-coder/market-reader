#!/bin/bash
# Runs one mode. The public log gets one word; everything else goes to a log file in the private store.
# Usage: run.sh <mode>
log="$STORE/${DATA:=data}/logs/$(TZ=Asia/Kolkata date +%F)/$1-$(TZ=Asia/Kolkata date +%H%M%S).log"
export DATA
mkdir -p "$(dirname "$log")"
echo started
if python collect.py "$1" > "$log" 2>&1; then echo finished; else echo failed; exit 1; fi
