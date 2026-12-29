#!/usr/bin/env bash
# On this branch only, which is never merged: this name plays the steps of a new user.
exec bash "$(dirname "$0")/../journey/run.sh" knative
