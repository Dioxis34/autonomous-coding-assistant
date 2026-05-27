# Sandbox image for the Autonomous Coding Assistant.
#
# The app launches one ephemeral, network-isolated container per code/test run:
#   docker run --rm --network none -v <workspace>:/work -w /work coding-agent-sandbox ...
# pytest is preinstalled so test runs don't pay an install cost each iteration.
#
# Build once:  docker build -t coding-agent-sandbox .
FROM python:3.11-slim

RUN pip install --no-cache-dir pytest==8.3.4

WORKDIR /work
