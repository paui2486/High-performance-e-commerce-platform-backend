#!/bin/bash

# Check if locust is installed
if ! command -v locust &> /dev/null; then
    echo "Locust could not be found. Please install it with: pip install locust"
    exit 1
fi

echo "Starting Locust Load Test..."
echo "Access the Web UI at: http://localhost:8089"
echo "Target Host: http://localhost:8000"

# Run locust
# -f: path to locustfile
# --host: base URL of the application to test
locust -f locustfile.py --host http://localhost:8000
