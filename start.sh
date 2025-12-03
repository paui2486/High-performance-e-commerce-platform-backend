#!/bin/bash
echo "🚀 啟動電商平台..."
cd docker
docker-compose up -d
echo "✅ 啟動完成！"
echo "📖 API 文件: http://localhost/docs"
echo "🏥 健康檢查: http://localhost/health"
