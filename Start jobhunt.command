#!/bin/bash
# Double-click this to start jobhunt. Closing this window stops the server.
cd "$(dirname "$0")"
exec python3 jobhunt.py serve
