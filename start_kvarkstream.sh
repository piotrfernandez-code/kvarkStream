#!/bin/bash
# Start kvarkStream if not already running
if ! pgrep -f "python3.*kvarkStream/server.py" > /dev/null; then
    cd /home/kvark/Documents/GitHub/kvarkStream
    nohup python3 -u server.py >> /tmp/kvarkstream.log 2>&1 &
    echo "$(date): kvarkStream started (PID $!)" >> /tmp/kvarkstream.log
fi
