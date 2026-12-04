FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MIRROR_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 镜像文件保存在挂载卷 /data 中，容器重建后演练数据仍在
VOLUME ["/data"]
EXPOSE 8000

# 单进程 + 多线程：镜像状态机与后台重建线程必须在同一进程内
CMD ["python", "-m", "app.server"]
