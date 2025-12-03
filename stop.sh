#!/bin/bash
echo "🛑 停止電商平台..."
cd docker
docker-compose down
echo "✅ 已停止"
