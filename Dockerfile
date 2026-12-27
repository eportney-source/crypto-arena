FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY arena.py index.html ./
ENV PORT=8080 ARENA_DB=/data/arena.db
RUN mkdir -p /data
EXPOSE 8080
CMD ["python","-u","arena.py"]
