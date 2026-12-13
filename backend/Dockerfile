FROM python:3.11-slim

WORKDIR /app

# 先装依赖再拷代码，充分利用构建缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080
# 端口与 config/settings.py 的 APP_PORT 默认值（8080）保持一致；
# 用 sh -c 才能让 ${APP_PORT:-8080} 在容器启动时展开（exec 形式不会解析变量）。
CMD ["sh", "-c", "uvicorn main:app --host ${APP_HOST:-0.0.0.0} --port ${APP_PORT:-8080}"]
